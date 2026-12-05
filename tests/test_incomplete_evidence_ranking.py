"""MODEL-34: absence is uncertainty, not a measured failure."""

import json
from dataclasses import asdict
from itertools import permutations
from pathlib import Path

import pytest

from pipeline.ranking import Candidate, score, rank, rank_report, format_report, build_candidates
from api.ranking.engine import (
    BENCHMARK_RANGES, USE_CASE_PROFILES, IncompleteEvidenceError, ModelData, RankingEngine,
    MIN_BENCHMARK_COVERAGE, WIZARD_BENCHMARK_COVERAGE, _benchmark_evidence,
    ranking_policy,
)
from schema.card import ModelCard
from schema.graph import CollectingSink


def candidate(name, scores):
    return Candidate(name, name, 'Test', None, benchmark_scores=scores)


def measured(name='measured', value=50.0):
    return candidate(name, {b: value for b in USE_CASE_PROFILES['coding']['benchmark_weights']})


def test_single_verified_high_score_is_unranked():
    candidate = Candidate(
        'lucky', 'Lucky', 'Test', 'llm-code',
        benchmark_scores={'scicode': 100.0},
        verified_benchmarks={'scicode'},
    )
    result = score(candidate, USE_CASE_PROFILES['coding'])
    assert result['score'] is None
    assert result['rank_status'] == 'unranked'
    assert result['evidence_basis'] != 'verified'


@pytest.mark.parametrize('profile,benchmark', [
    ('coding', 'arena_elo_coding'), ('reasoning', 'gpqa_diamond'),
])
def test_real_astra_is_visible_unranked_instead_of_ranked_low(profile, benchmark):
    """Sparse real-card evidence is visible and unranked, never a low numeric rank.

    GPT-6 Astra is the fixture. Coverage will rise as evidence is attached; when
    it reaches MIN_BENCHMARK_COVERAGE this test should fail and the fixture
    should be replaced, not the assertion weakened to let a rankable model pass.
    """
    path = Path(__file__).resolve().parents[1] / 'models/openai/gpt-6-astra.md'
    astra = build_candidates([ModelCard.from_yaml_file(path)], CollectingSink())[0]
    report = rank_report([astra], profile, limit=10)
    assert report['ranking_status'] == 'unavailable'
    assert report['ranked'] == []
    row, = report['unranked']
    assert row['model_id'] == 'openai/gpt-6-astra'
    assert row['rank'] is row['score'] is None
    assert row['unranked_reason'] == 'insufficient_benchmark_evidence'
    assert 0 < row['benchmark_coverage'] < MIN_BENCHMARK_COVERAGE
    assert row['benchmark_count'] >= 1
    assert row['benchmark_estimate'] is not None
    assert row['score_upper_bound'] > row['score_lower_bound']
    assert row['evidence_basis'] != 'verified'
    assert benchmark in row['benchmark_contributions']
    text = format_report(report)
    assert 'UNRANKED  GPT-6 Astra' in text
    assert 'not ranked low' in text


def test_lucky_model_cannot_top_profile_even_with_all_auxiliary_bonuses():
    lucky = candidate('Lucky', {'scicode': 100.0})
    lucky.model_type = 'llm-code'
    lucky.capability_tiers = {k: 'tier-1' for k in USE_CASE_PROFILES['coding']['capability_weights']}
    lucky.context_window = 10_000_000
    lucky.cost_input = 0.0
    report = rank_report([lucky, measured(value=0.0)], 'coding', limit=1, cost_weight=0.25)
    assert report['ranking_status'] == 'partial'
    assert [r['model_id'] for r in report['ranked']] == ['measured']
    assert report['ranked'][0]['score'] == 0.0
    assert report['ranked'][0]['rank'] == 1
    assert report['unranked'][0]['model_id'] == 'Lucky'
    assert report['unranked'][0]['score'] is None
    assert report['unranked'][0]['score_lower_bound'] > report['ranked'][0]['score']


def test_measured_zero_and_absence_have_different_meaning():
    profile = {'benchmark_weights': {'scicode': 0.5, 'critpt': 0.5}, 'context_weight': 0}
    zero = score(candidate('zero', {'scicode': 0.0, 'critpt': 0.0}), profile)
    absent = score(candidate('absent', {}), profile)
    assert zero['score'] == zero['benchmark_estimate'] == 0.0
    assert zero['rank_status'] == 'ranked'
    assert zero['score_lower_bound'] == zero['score_upper_bound'] == 0.0
    assert absent['score'] is absent['benchmark_estimate'] is None
    assert absent['score_lower_bound'] == 0.0
    # Bound formula: 40 * missing weight. Here M=1 on a benchmarks-only profile.
    # Update if the coefficient in _benchmark_evidence changes, not if the catalogue does.
    assert absent['score_upper_bound'] == 40.0
    assert absent['evidence_basis'] == 'none'


# Cases sit on MIN_BENCHMARK_COVERAGE / MIN_BENCHMARK_COUNT. They move with those
# constants; do not retune the fractions to match a catalogue snapshot.
@pytest.mark.parametrize('weights,scores,expected', [
    ({'a': MIN_BENCHMARK_COVERAGE / 2, 'b': MIN_BENCHMARK_COVERAGE / 2,
      'c': 1 - MIN_BENCHMARK_COVERAGE}, {'a': 90, 'b': 90}, 'ranked'),
    ({'a': MIN_BENCHMARK_COVERAGE / 2 - 0.01, 'b': MIN_BENCHMARK_COVERAGE / 2,
      'c': 1 - (MIN_BENCHMARK_COVERAGE - 0.01)}, {'a': 90, 'b': 90}, 'unranked'),
    ({'a': .9, 'b': .1}, {'a': 100}, 'unranked'),
    ({'a': 1.0}, {'a': 0}, 'ranked'),
    ({'a': 0, 'b': 1}, {'a': 100}, 'unranked'),
    ({}, {}, 'unranked'),
])
def test_eligibility_requires_weighted_coverage_and_count(weights, scores, expected):
    result = _benchmark_evidence(scores, {'benchmark_weights': weights})
    assert result['rank_status'] == expected


@pytest.mark.parametrize('value', [float('nan'), float('inf'), -float('inf'), None])
def test_nonfinite_or_null_measurements_are_absent(value):
    result = _benchmark_evidence({'scicode': value}, {'benchmark_weights': {'scicode': 1}})
    assert result['benchmark_count'] == 0
    assert result['benchmark_estimate'] is None
    assert result['benchmark_coverage'] == 0


def test_coverage_does_not_change_when_an_unmeasured_candidate_is_added():
    pool = [measured()]
    original = rank_report(pool, 'coding')
    enlarged = rank_report([*pool, candidate('new', {})], 'coding')
    assert original['ranked'] == enlarged['ranked']
    assert enlarged['unranked_count'] == 1


def test_deleting_a_measurement_widens_bounds_without_imputation():
    profile = {'benchmark_weights': {'scicode': .5, 'critpt': .25, 'hle': .25}}
    full = _benchmark_evidence({'scicode': 60, 'critpt': 40, 'hle': 20}, profile)
    partial = _benchmark_evidence({'scicode': 60, 'critpt': 40}, profile)
    assert partial['rank_status'] == 'ranked'
    assert partial['benchmark_lower_bound'] < full['benchmark_lower_bound']
    assert partial['benchmark_upper_bound'] > full['benchmark_upper_bound']
    assert partial['benchmark_estimate'] == pytest.approx((60 * .5 + 40 * .25) / .75)
    # Width is 40 * missing weight (hle 0.25). Update if the bound coefficient changes.
    assert partial['benchmark_upper_bound'] - partial['benchmark_lower_bound'] == 10


def test_verified_index_is_not_renormalized_into_a_dominant_contribution():
    weights = USE_CASE_PROFILES['coding']['benchmark_weights']
    scicode_w = weights['scicode']
    row = score(candidate('sparse', {'scicode': 100}), USE_CASE_PROFILES['coding'])
    assert row['rank_status'] == 'unranked'
    assert row['benchmark_estimate'] == pytest.approx(100)
    # 0.40 / 40 are the bound coefficients in _benchmark_evidence; scicode_w is
    # whatever share the cap currently assigns. A renormalized 100 would miss both.
    assert row['benchmark_lower_bound'] == pytest.approx(0.40 * 100 * scicode_w)
    missing_weight = sum(w for b, w in weights.items() if b != 'scicode')
    assert row['benchmark_upper_bound'] == pytest.approx(
        row['benchmark_lower_bound'] + 40.0 * missing_weight)


def test_verified_requires_complete_profile_inputs_and_weighted_coverage():
    full = measured()
    full.verified_benchmarks = set(full.benchmark_scores)
    assert score(full, USE_CASE_PROFILES['coding'])['evidence_basis'] == 'verified'
    del full.benchmark_scores['terminal_bench']
    row = score(full, USE_CASE_PROFILES['coding'])
    assert row['rank_status'] == 'ranked'
    assert row['evidence_basis'] == 'partial-verified'
    deleted = USE_CASE_PROFILES['coding']['benchmark_weights']['terminal_bench']
    assert row['verified_benchmark_coverage'] == pytest.approx(1.0 - deleted)


def test_legacy_list_caller_gets_ranked_models_when_others_lack_evidence():
    mixed = [measured(), candidate('no evidence', {})]
    ranked = rank(mixed, 'coding', limit=1)
    assert [r['model_id'] for r in ranked] == ['measured']
    assert ranked[0]['rank'] == 1
    report = rank_report(mixed, 'coding', limit=1)
    assert report['ranking_status'] == 'partial'
    assert report['unranked_count'] == 1
    assert report['unranked'][0]['score'] is None
    assert rank([measured()], 'coding')[0]['rank'] == 1
    assert rank([], 'coding') == []
    assert rank([candidate('no evidence', {})], 'coding') == []


def test_incomplete_evidence_error_still_wraps_a_report_for_strict_callers():
    report = rank_report([candidate('x', {})], 'coding')
    error = IncompleteEvidenceError(report)
    assert error.report is report
    assert 'not ranked low' in str(error)


def test_empty_unavailable_and_truncated_are_distinct():
    assert rank_report([], 'coding')['ranking_status'] == 'empty'
    empty_evidence = rank_report([candidate('x', {})], 'coding', limit=0)
    assert empty_evidence['ranking_status'] == 'unavailable'
    assert empty_evidence['unranked_count'] == len(empty_evidence['unranked']) == 1
    truncated = rank_report([measured()], 'coding', limit=0)
    assert truncated['ranking_status'] == 'complete'
    assert truncated['ranked_count'] == 1
    assert truncated['ranked'] == []


def test_engine_and_offline_scoring_share_evidence_semantics():
    sparse = candidate('sparse', {'scicode': 100})
    for c in [sparse, measured()]:
        model = ModelData(c.model_id, c.display_name, benchmark_scores=c.benchmark_scores)
        engine_row = asdict(RankingEngine(None)._score(model, USE_CASE_PROFILES['coding']))
        offline_row = score(c, USE_CASE_PROFILES['coding'])
        for key in ['rank_status', 'score', 'benchmark_estimate', 'benchmark_coverage',
                    'benchmark_lower_bound', 'benchmark_upper_bound', 'missing_benchmarks',
                    'score_lower_bound', 'score_upper_bound', 'benchmark_contributions']:
            assert engine_row[key] == offline_row[key], key


def test_graph_engine_list_interface_returns_ranked_and_report_keeps_unranked(monkeypatch):
    engine = RankingEngine(None)
    models = [ModelData('x', 'Unknown'), ModelData('y', 'Measured',
              benchmark_scores=measured().benchmark_scores)]
    monkeypatch.setattr(engine, '_fetch_candidates', lambda *args: models)
    report = engine.rank_report('coding', limit=1)
    assert report['ranking_status'] == 'partial'
    assert report['ranked'][0].rank == 1
    assert report['unranked'][0].score is None
    assert 'Unranked for insufficient' in report['unranked'][0].reasons[0]
    ranked = engine.rank('coding', limit=1)
    assert [row.model_id for row in ranked] == ['y']
    assert ranked[0].rank == 1



@pytest.mark.parametrize("limit, expected", [(1, ["lab/a"]), (3, ["lab/a", "lab/b", "lab/c"])])
def test_graph_rank_exact_ties_are_independent_of_candidate_order(monkeypatch, limit, expected):
    measurements = {name: sum(BENCHMARK_RANGES[name]) / 2
                    for name in USE_CASE_PROFILES["safety"]["benchmark_weights"]}
    candidates = [ModelData(mid, mid, model_type="safety-classifier", benchmark_scores=measurements)
                  for mid in ["lab/a", "lab/b", "lab/c"]]
    engine = RankingEngine(None)
    for ordering in permutations(candidates):
        monkeypatch.setattr(engine, "_fetch_candidates", lambda *args: ordering)
        rows = engine.rank_report("safety", limit=limit)["ranked"]
        assert [row.model_id for row in rows] == expected
        assert [row.rank for row in rows] == list(range(1, limit + 1))


def test_graph_rank_preserves_score_elo_and_parameter_priorities(monkeypatch):
    candidates = []
    for mid, fraction, elo, parameters in [
        ("lab/score", 0.75, None, None),
        ("lab/elo", 0.5, 1200, 1),
        ("lab/parameters", 0.5, 1000, 200),
        ("lab/b", 0.5, 1000, 100),
        ("lab/a", 0.5, 1000, 100),
        ("lab/unknown", 0.5, None, None),
    ]:
        measurements = {name: low + fraction * (high - low)
                        for name in USE_CASE_PROFILES["safety"]["benchmark_weights"]
                        for low, high in [BENCHMARK_RANGES[name]]}
        candidates.append(ModelData(mid, mid, model_type="safety-classifier",
                                    benchmark_scores=measurements, arena_elo_overall=elo,
                                    total_parameters=parameters))
    engine = RankingEngine(None)
    monkeypatch.setattr(engine, "_fetch_candidates", lambda *args: candidates)
    rows = engine.rank_report("safety")["ranked"]
    assert [row.model_id for row in rows] == [
        "lab/score", "lab/elo", "lab/parameters", "lab/a", "lab/b", "lab/unknown",
    ]
    assert rows[0].score > rows[1].score
    assert len({row.score for row in rows[1:]}) == 1

def test_export_versions_changed_shape_and_keeps_unranked_models(tmp_path, monkeypatch):
    from pipeline import ranking
    monkeypatch.setattr(ranking, 'build_candidates', lambda *args, cited_facts=None: [measured(), candidate('x', {})])
    ranking.write_export(tmp_path, [], CollectingSink(), {'commit': 'test'})
    payload = json.loads((tmp_path / 'rankings.json').read_text())
    assert payload['schema_version'] == '2.0'
    report = payload['rankings']['coding']
    assert report['ranking_status'] == 'partial'
    assert report['ranked'][0]['rank'] == 1
    assert report['unranked'][0]['model_id'] == 'x'
    assert report['unranked'][0]['score'] is None
    profiles = json.loads((tmp_path / 'profiles.json').read_text())
    assert profiles['ranking_policy']['min_benchmark_coverage'] == MIN_BENCHMARK_COVERAGE
    assert profiles['ranking_policy']['wizard_min_benchmark_coverage'] == WIZARD_BENCHMARK_COVERAGE
    assert report['policy']['min_benchmark_coverage'] == WIZARD_BENCHMARK_COVERAGE
    assert report['policy']['cli_min_benchmark_coverage'] == MIN_BENCHMARK_COVERAGE


def test_wizard_floor_is_below_cli_and_does_not_change_cli_default():
    assert WIZARD_BENCHMARK_COVERAGE == 0.25
    assert MIN_BENCHMARK_COVERAGE == 0.50
    weights = {'a': 0.18, 'b': 0.18, 'c': 0.64}
    scores = {'a': 90, 'b': 90}
    cli = _benchmark_evidence(scores, {'benchmark_weights': weights})
    wizard = _benchmark_evidence(scores, {'benchmark_weights': weights},
                                 min_coverage=WIZARD_BENCHMARK_COVERAGE)
    assert cli['benchmark_coverage'] == pytest.approx(0.36)
    assert cli['benchmark_count'] == 2
    assert cli['rank_status'] == 'unranked'
    assert wizard['rank_status'] == 'ranked'
    assert ranking_policy()['min_benchmark_coverage'] == MIN_BENCHMARK_COVERAGE
    assert ranking_policy(min_benchmark_coverage=WIZARD_BENCHMARK_COVERAGE)[
        'min_benchmark_coverage'] == WIZARD_BENCHMARK_COVERAGE


def test_cli_report_is_explicit_in_json_and_text(monkeypatch, capsys):
    from pipeline import ranking
    monkeypatch.setattr('pipeline.load.load_models', lambda root: [])
    monkeypatch.setattr(ModelCard, 'from_yaml_file', lambda path: None)
    monkeypatch.setattr('schema.graph.derive_graph', lambda cards: CollectingSink())
    monkeypatch.setattr(ranking, 'build_candidates', lambda *args, cited_facts=None: [measured(), candidate('Absent', {})])
    monkeypatch.setattr('sys.argv', ['pipeline.ranking', 'coding', '--json'])
    ranking.main()
    payload = json.loads(capsys.readouterr().out)
    assert payload['schema_version'] == '2.0'
    assert payload['unranked'][0]['rank'] is None
    monkeypatch.setattr('sys.argv', ['pipeline.ranking', 'coding'])
    ranking.main()
    output = capsys.readouterr().out
    assert '1. ' in output and '  measured  coverage 100%' in output
    assert 'UNRANKED  Absent' in output
    assert 'not ranked low' in output


def test_disabled_benchmark_does_not_raise_required_measurement_count():
    row = score(Candidate(
        'synthetic', 'Synthetic', 'Example', 'llm-code',
        benchmark_scores={'a': 50},
    ), {
        'benchmark_weights': {'a': 1.0, 'disabled': 0.0},
        'cost_weight': 0,
        'context_weight': 0,
    })
    assert row['rank_status'] == 'ranked'
    assert row['required_benchmark_count'] == row['benchmark_count'] == 1
    assert row['benchmark_coverage'] == 1.0
    assert row['score'] == 20.0
    assert row['missing_benchmarks'] == []


def test_rows_that_print_the_same_score_keep_their_unrounded_order():
    """MODEL-620: order and `limit` read the unrounded total, not the 2 dp score.

    'Alpha' sorts first by name, but 'Zulu' scores a little higher; both print
    the same rounded score. Sorting on the rounded value put Alpha first and
    `limit: 1` dropped the higher scorer.
    """
    alpha, zulu = measured('Alpha', 50.0), measured('Zulu', 50.004)
    report = rank_report([alpha, zulu], 'coding', limit=1)
    full = rank_report([alpha, zulu], 'coding', limit=2)['ranked']
    assert full[0]['score'] == full[1]['score']
    assert [r['model_id'] for r in full] == ['Zulu', 'Alpha']
    assert [r['rank'] for r in full] == [1, 2]
    assert [r['model_id'] for r in report['ranked']] == ['Zulu']


def test_exactly_equal_totals_fall_back_to_name_then_id():
    rows = rank_report([measured('beta', 50.0), measured('Alpha', 50.0)], 'coding')['ranked']
    assert [r['model_id'] for r in rows] == ['Alpha', 'beta']

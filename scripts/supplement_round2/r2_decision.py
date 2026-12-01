"""Frozen Druid truth, complete two-endpoint enumeration, and decision summaries."""

import argparse
from collections import Counter
import csv
import ctypes
from fractions import Fraction
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import subprocess

import numpy as np

from wowfs.experiments.co_native_analysis import _domain


WORLD = 'co_druid_passive_resources__validation_02'
NAMED = {'AB': ('a04', 'x1'), 'AC': ('a04', 'x3'), 'BC': ('x1', 'x3'), 'ABC': ('a04', 'x1', 'x3')}
ORIGINAL = 'paired_bonferroni_t_original'
CONSERVATIVE = 'paired_bonferroni_t_halfwidth_x_1p5'
METHODS = (ORIGINAL, CONSERVATIVE)
STATES = {-1: 'NO', 0: 'UNKNOWN', 1: 'YES'}
ENDPOINTS = ('lower', 'upper')


class DecisionIncomplete(ValueError):
    """No decision is allowed without a fully supported initial history."""


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def write_json(path, data):
    with path.open('x') as stream:
        json.dump(data, stream, sort_keys=True, indent=2, allow_nan=False)
        stream.write('\n')


def write_csv(path, rows):
    with path.open('x', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


@lru_cache(maxsize=1)
def _kernel():
    source = Path(__file__).with_name('r2_decision_kernel.c')
    flags = ('-std=c11', '-O3', '-fPIC', '-shared')
    identity = hashlib.sha256(source.read_bytes() + ' '.join(flags).encode()).hexdigest()[:24]
    cache = Path(os.environ['WOWFS_WORK_ROOT']) / 'build/supplement-round2'
    cache.mkdir(parents=True, exist_ok=True)
    library = cache / f'decision-{identity}.so'
    if not library.exists():
        temporary = cache / f'{library.name}.{os.getpid()}.tmp'
        subprocess.run(['gcc', *flags, str(source), '-o', str(temporary)], check=True)
        os.replace(temporary, library)
    implementation = ctypes.CDLL(str(library))
    u64 = np.ctypeslib.ndpointer(dtype=np.uint64, flags='C_CONTIGUOUS')
    u8 = np.ctypeslib.ndpointer(dtype=np.uint8, flags='C_CONTIGUOUS')
    implementation.druid_publications.argtypes = [ctypes.c_size_t, ctypes.c_size_t, u64, u64, u64, u64,
                                                 ctypes.c_uint64, ctypes.c_uint64, u8]
    implementation.druid_publications.restype = ctypes.c_int
    implementation.druid_project_targets.argtypes = [ctypes.c_size_t, u8]
    implementation.druid_project_targets.restype = None
    return implementation


def _row_mask(flags):
    """Pack each complete 32-row comparison against competitors as a row bitset."""
    return np.packbits(flags, axis=-1, bitorder='little').view('<u4').astype(np.uint64).reshape(flags.shape[:-1])


class DecisionDomain:
    """Compile the fixed Druid publication universe before observing any data."""

    def __init__(self, world, moments, rule):
        domain = _domain(world, 'base')
        self.items = tuple(domain['left'] + domain['right'])
        self.history = frozenset(world['history'])
        self.optional_items = tuple(sorted(set(self.items) - self.history))
        self.optional_index = {item: bit for bit, item in enumerate(self.optional_items)}
        self.supports = tuple(frozenset(names) for names in domain['supports'])
        self.configuration_ids = tuple(domain['configuration_ids'])
        self.named_masks = {key: self.target_mask(items) for key, items in NAMED.items()}
        received = moments['domain']
        if (world['world_id'] != WORLD or len(self.items) != 12 or len(self.optional_items) != 10
                or len(self.supports) != 32 or len(world['tasks']) != 2
                or tuple(map(tuple, received['pairs'])) != tuple(domain['pairs'])
                or tuple(received['configuration_ids']) != self.configuration_ids
                or tuple(received['task_ids']) != tuple(domain['task_ids'])
                or [Fraction(str(w)) for w in world['task_weights']] != [Fraction(1, 2)] * 2
                or any(Fraction(rule[key]) != Fraction(1, 2) for key in ('retention_mass', 'gain_mass'))
                or Fraction(rule['tolerance']) != Fraction(1, 100)):
            raise ValueError('Input differs from the fixed Druid domain and 1% half-mass contract')
        self.target_count = 1 << len(self.optional_items)
        item_bits = {item: 1 << bit for bit, item in enumerate(self.items)}
        self.source_bits = np.asarray([sum(item_bits[i] for i in s) for s in self.supports], dtype=np.uint64)
        self.publication_bits = np.asarray([sum(item_bits[i] for i in self.names(m) | self.history)
                                            for m in range(self.target_count)], dtype=np.uint64)
        activated = ((self.publication_bits[:, None] & self.source_bits) == self.source_bits)
        self.active_bits = _row_mask(activated)
        self.history_rows = np.flatnonzero(activated[0])
        if not len(self.history_rows) or np.any(self.active_bits == 0):
            raise ValueError('History must activate a physical row in every publication')
        self.kernel = _kernel()

    def names(self, mask):
        return frozenset(name for bit, name in enumerate(self.optional_items) if mask & (1 << bit))

    def target_mask(self, items):
        return sum(1 << self.optional_index[item] for item in set(items) - self.history)

    def _publications(self, cap, gain, retention):
        cap_bad = _row_mask(np.any(cap < 0, axis=0)).item()
        gain_good = _row_mask(np.any(np.all(gain[:, :, self.history_rows] >= 0, axis=2), axis=0)).item()
        bad = _row_mask(retention < 0)
        accepted = np.empty(self.target_count, dtype=np.uint8)
        initial_ok = self.kernel.druid_publications(self.target_count, len(self.supports), self.active_bits,
                                                   self.publication_bits, self.source_bits, bad,
                                                   cap_bad, gain_good, accepted)
        return accepted, bool(initial_ok)

    def publication_families(self, bounds):
        arrays = {}
        for family, shape in [('cap', (2, 32)), ('gain', (2, 32, 32)), ('retention', (2, 32, 32))]:
            lo, hi = (np.asarray(bounds[f'{family}_{side}'], dtype=np.float64) for side in ENDPOINTS)
            if lo.shape != shape or hi.shape != shape or not np.isfinite(lo).all() or not np.isfinite(hi).all() or np.any(lo > hi):
                raise DecisionIncomplete(f'Invalid {family} confidence endpoints')
            arrays[family] = (lo, hi)
        inner, initial_inner = self._publications(*(arrays[family][0] for family in ('cap', 'gain', 'retention')))
        outer, initial_outer = self._publications(*(arrays[family][1] for family in ('cap', 'gain', 'retention')))
        if not initial_inner or not initial_outer:
            raise DecisionIncomplete('Initial history lacks a complete supported classification')
        if np.any(inner > outer):
            raise RuntimeError('Supported publications outside possible publications')
        return inner, outer

    def project(self, valid):
        projected = np.asarray(valid, dtype=np.uint8).copy()
        if projected.shape != (self.target_count,):
            raise ValueError('Unexpected target mask count')
        self.kernel.druid_project_targets(self.target_count, projected)
        return projected.astype(bool)

    def classify(self, bounds):
        inner, outer = self.publication_families(bounds)
        return np.where(self.project(inner), 1, np.where(self.project(outer), 0, -1)).astype(np.int8)


def _project_direct(domain, valid):
    return np.asarray([any((target & publication) == target for publication in valid)
                       for target in range(domain.target_count)], dtype=bool)


def _load_catalogue(native):
    from wowfs.experiments.co_review_check import load_moments

    manifest = json.loads((native / 'ANALYSIS_MANIFEST.json').read_bytes())
    registry = native / 'CATALOG_REGISTRY.jsonl'
    if digest(registry) != manifest['registry_sha256']:
        raise ValueError('Round 1 catalogue registry hash differs')
    world = next(w for w in map(json.loads, registry.read_text().splitlines()) if w['world_id'] == WORLD)
    moments = load_moments(native / WORLD, world)
    return world, moments, manifest['rule']


def build_truth(native, bank_path, fresh_bounds, output):
    # The two independent truth mechanisms share only the contract and the exact mean responses.
    from confidence_solver import IntervalSolver, make_problem, oracle_exhaustive
    from wowfs.experiments.co_exact import Configuration, Model, exhaustive

    world, moments, rule = _load_catalogue(native)
    domain = DecisionDomain(world, moments, rule)
    with np.load(bank_path, allow_pickle=False) as template:
        bank = template['paired_bank']
        if bank.dtype != np.float64 or bank.shape != (16384, 2, 32) or not np.isfinite(bank).all():
            raise ValueError('Frozen paired empirical bank dimensions or values changed')
        rational = [[sum(map(Fraction.from_float, bank[:, q, c])) / len(bank) for c in range(32)] for q in range(2)]
        truth_mean = np.asarray(rational, dtype=np.float64)
        archived_mean = template['empirical_bank_mean']
        np.testing.assert_allclose(truth_mean, archived_mean, rtol=1e-13, atol=1e-12)
        np.testing.assert_allclose(truth_mean, moments['means'], rtol=1e-13, atol=1e-12)
    reference = [task[i] for task, i in zip(rational, moments['reference_indices'], strict=True)]
    gains = [r * Fraction(rule['gain']) for r in reference]
    tolerances = [r * Fraction(rule['tolerance']) for r in reference]
    caps = [r * (1 + Fraction(rule['headroom'])) for r in reference]
    slots = _domain(world, 'base')
    model = Model({**{i: 0 for i in slots['left']}, **{i: 1 for i in slots['right']}},
                  tuple(Configuration(s, tuple(task[c] for task in rational)) for c, s in enumerate(domain.supports)),
                  tuple(str(w) for w in world['task_weights']), tuple(tolerances), rule['retention_mass'],
                  domain.history, tuple(caps), tuple(gains), rule['gain_mass'])
    exact_output = exhaustive(model, all_solutions=True)
    if exact_output['status'] not in ('YES', 'NO'):
        raise ValueError('The exact known-mean Druid initial history is invalid')
    exact_valid = sorted(domain.target_mask(p) for p in exact_output['solutions'])

    # CP-SAT consumes exact comparison signs. The signs are formed from the
    # rational contrast inputs using >=; a tie is not an excluded comparison.
    signs, tie_counts = {}, {}
    for kind in ('cap', 'gain', 'retention'):
        if kind == 'cap':
            raw = [[cap - c for c in row] for cap, row in zip(caps, rational, strict=True)]
        else:
            directions = [-value for value in gains] if kind == 'gain' else tolerances
            raw = [[[c - d + shift for d in row] for c in row] for shift, row in zip(directions, rational, strict=True)]
        arr = np.asarray(raw, dtype=object)
        tie_counts[kind] = int(np.count_nonzero(arr == 0))
        signs.update({f'{kind}_{side}': np.where(arr >= 0, 1.0, -1.0) for side in ENDPOINTS})
    problem = make_problem(world, moments, signs, rule, 'base')
    cp_valid, backend_status, complete = IntervalSolver(problem, 'lower').enumerate_publications()
    cp_masks = sorted(domain.target_mask(p) for p in cp_valid)
    truth = _project_direct(domain, exact_valid)
    if not complete or exact_valid != cp_masks or not np.array_equal(truth, _project_direct(domain, cp_masks)):
        raise RuntimeError('Exact exhaustive and CP-SAT truth families differ or solver is incomplete')

    # Compare both complete native publication families on archived fixtures.
    # This is a deterministic fixture check, without new validation RNG.
    checks = []
    fixtures = [('exact_truth_signs', signs)]
    for label, path in [('old_Round1', native / WORLD / 'BOUNDS.npz'), ('fresh_Round1', fresh_bounds)]:
        with np.load(path, allow_pickle=False) as saved:
            fixtures.append((label, dict(saved.items())))
    fixtures.append(('inclusive_zero_margin_fixture', {key: np.zeros_like(val) for key, val in signs.items()}))
    for label, bounds in fixtures:
        direct, _, count = oracle_exhaustive(make_problem(world, moments, bounds, rule, 'base'))
        lower, upper = domain.publication_families(bounds)
        for actual, endpoint in zip((lower, upper), ENDPOINTS, strict=True):
            expected = sorted(domain.target_mask(p) for p in direct[endpoint])
            if not np.array_equal(np.flatnonzero(actual), expected) or not np.array_equal(domain.project(actual), _project_direct(domain, expected)):
                raise RuntimeError(f'Fast enumerator differs from direct fixture {label}/{endpoint}')
        checks.append(dict(fixture=label, publications_checked=count, inner_valid=int(lower.sum()),
                           outer_valid=int(upper.sum()), both_publication_and_target_sets_identical=True))
    record = dict(status='PASS', world_id=WORLD, world_sha256=world['world_sha256'],
                  source='Exact rational arithmetic on the frozen float64 empirical-bank atoms, with reference-compatible inference view.',
                  bank_path=str(bank_path), bank_sha256=digest(bank_path), sample_count=len(bank),
                  truth_mean=[[str(v) for v in row] for row in rational], truth_mean_float64=truth_mean.tolist(),
                  truth_mean_max_difference_from_round1_empirical_float64=float(np.max(np.abs(truth_mean - archived_mean))),
                  order='Least significant bit is first in sorted optional_items.', history=sorted(domain.history),
                  optional_items=list(domain.optional_items), configuration_ids=list(domain.configuration_ids),
                  named_query_masks=domain.named_masks, valid_publication_masks=exact_valid, cp_sat_publication_masks=cp_masks,
                  cp_sat_status=backend_status, cp_sat_complete=complete, exact_comparison_zero_ties=tie_counts,
                  target_truth=truth.tolist(), target_count=domain.target_count,
                  feasible_target_count=int(truth.sum()), named_truth={k: bool(truth[m]) for k, m in domain.named_masks.items()},
                  reference_indices=moments['reference_indices'], rule=rule, model_sha256=model.digest, enumerator_fixtures=checks)
    write_json(output / 'evidence/druid_E_truth.json', record)
    write_csv(output / 'tables/e_truth_all_target_masks.csv', [dict(target_mask=m, items='|'.join(sorted(domain.names(m))),
                                                               truth_feasible=bool(truth[m]), valid_published_mask=m in exact_valid)
                                                          for m in range(domain.target_count)])
    print(json.dumps({key: record[key] for key in ('status', 'target_count', 'feasible_target_count', 'named_truth',
                     'cp_sat_status', 'truth_mean_max_difference_from_round1_empirical_float64', 'enumerator_fixtures')}, indent=2))


def _interval(count, n):
    from scipy.stats import beta

    if not n:
        return '', ''
    return ((float(beta.ppf(.025, count, n - count + 1)) if count else 0.),
            (float(beta.ppf(.975, count + 1, n - count)) if count < n else 1.))


def _state_counts(rows, truth, mask_lookup):
    observations = np.stack([np.frombuffer(r['target_codes'], dtype=np.int8) for r in rows])
    if observations.shape != (len(rows), len(truth)) or not np.isin(observations, list(STATES)).all():
        raise ValueError('Invalid decision state code or target universe in shard')
    errors_yes = (observations == 1) & ~truth
    errors_no = (observations == -1) & truth
    yy = errors_yes.sum(axis=1)
    nn = errors_no.sum(axis=1)
    unknown = (observations == 0).sum(axis=1)
    correct_yes = ((observations == 1) & truth).sum(axis=1)
    correct_no = ((observations == -1) & ~truth).sum(axis=1)
    fields = dict(false_yes_count=yy, false_no_count=nn, correct_yes_count=correct_yes, correct_no_count=correct_no,
                  unknown_count=unknown, definite_count=len(truth) - unknown,
                  **{key: observations[:, mask] for key, mask in mask_lookup.items()})
    for key, expected in fields.items():
        if not np.array_equal(expected, [row[key] for row in rows]):
            raise ValueError(f'Decision summary recomputation differs on {key}')
    return observations, errors_yes, errors_no


def summarize_decisions(output):
    import pyarrow as pa
    import pyarrow.parquet as pq

    evidence = json.loads((output / 'evidence/druid_E_truth.json').read_bytes())
    truth = np.asarray(evidence['target_truth'], dtype=bool)
    n_rep = json.loads((output / 'round2_freeze.json').read_bytes())['outer_repetitions']
    group_keys = ('procedure_failure_or_incomplete', 'complete', 'replicates_any_false_yes', 'replicates_any_false_no',
                  'replicates_any_false_definite', 'event_covers_and_all_definite_correct',
                  'event_fails_and_all_definite_correct', 'event_fails_and_false_definite')
    results = {key: {'frequency': np.zeros((5, len(truth)), dtype=np.int64), 'counts': Counter(dict.fromkeys(group_keys, 0)),
                     'definite': Counter(), 'unknown': Counter(), 'named': {label: Counter() for label in NAMED}}
               for key in METHODS}
    failed_event_rows = []
    expected_ids = []
    columns = ['replicate_id', 'method', 'seed_namespace', 'dataset_sha256', 'joint_coverage_success',
               'procedure_failure', 'error', 'stage', 'target_codes', 'false_yes_count', 'false_no_count',
               'correct_yes_count', 'correct_no_count', 'unknown_count', 'definite_count', *NAMED]
    failed_schema = None
    for path in sorted((output / 'checkpoints').glob('validation_E_*.parquet')):
        shard = pq.read_table(path, columns=columns)
        if failed_schema is None:
            failed_schema = pa.schema([(name, pa.string() if name in NAMED else shard.schema.field(name).type)
                                       for name in columns if name != 'target_codes'])
        batch = shard.to_pylist()
        schedules = [[r for r in batch if r['method'] == method] for method in METHODS]
        ident = [(r['replicate_id'], r['seed_namespace'], r['dataset_sha256']) for r in schedules[0]]
        if len(schedules[0]) * 2 != len(batch) or ident != [(r['replicate_id'], r['seed_namespace'], r['dataset_sha256']) for r in schedules[1]]:
            raise ValueError(f'Shard methods are not paired by dataset: {path}')
        expected_ids.extend(r[0] for r in ident)
        for a, b in zip(*schedules, strict=True):
            if a['target_codes'] is not None and b['target_codes'] is not None:
                aa, bb = (np.frombuffer(row['target_codes'], dtype=np.int8) for row in (a, b))
                if np.any((bb != 0) & (aa != bb)):
                    raise RuntimeError('Widening created a new definite label or reversed a definite label')
        for method, method_rows in zip(METHODS, schedules, strict=True):
            result = results[method]
            if any(bool(r['procedure_failure']) != (r['target_codes'] is None) for r in method_rows):
                raise RuntimeError('Procedure failure/decision vector mismatch')
            success = [r for r in method_rows if not r['procedure_failure']]
            result['counts']['procedure_failure_or_incomplete'] += len(method_rows) - len(success)
            if success:
                states, false_yes, false_no = _state_counts(success, truth, evidence['named_query_masks'])
                for i, values in enumerate([states == 1, states == -1, states == 0, false_yes, false_no]):
                    result['frequency'][i] += values.sum(axis=0)
                yes = false_yes.any(axis=1)
                no = false_no.any(axis=1)
                any_error = yes | no
                covered = np.asarray([r['joint_coverage_success'] for r in success], dtype=bool)
                if np.any(any_error & covered):
                    raise RuntimeError('A coverage-success replicate produced a false definite decision')
                result['counts'].update(complete=len(success), replicates_any_false_yes=int(yes.sum()),
                                        replicates_any_false_no=int(no.sum()), replicates_any_false_definite=int(any_error.sum()),
                                        event_covers_and_all_definite_correct=int(covered.sum()),
                                        event_fails_and_all_definite_correct=int((~covered & ~any_error).sum()),
                                        event_fails_and_false_definite=int((~covered & any_error).sum()))
                result['definite'].update(r['definite_count'] for r in success)
                result['unknown'].update(r['unknown_count'] for r in success)
                for label in NAMED:
                    result['named'][label].update(STATES[r[label]] for r in success)
                failed_event_rows.extend({k: (STATES[r[k]] if k in NAMED else r[k]) for k in columns if k != 'target_codes'}
                                         for r in success if not r['joint_coverage_success'])
            failed_event_rows.extend({k: (STATES[r[k]] if k in NAMED and r[k] is not None else r[k])
                                      for k in columns if k != 'target_codes'}
                                     for r in method_rows if r['procedure_failure'])
    if sorted(expected_ids) != list(range(n_rep)):
        raise RuntimeError('Missing or duplicate frozen validation IDs in decision shards')

    summaries, masks, distributions, named_rows = [], [], [], []
    for method in METHODS:
        data = results[method]
        counts = data['counts']
        definite = np.repeat(list(data['definite']), list(data['definite'].values()))
        observed_errors = counts['replicates_any_false_definite']
        errors_with_incomplete = observed_errors + counts['procedure_failure_or_incomplete']
        lower = _interval(observed_errors, n_rep)[0]
        upper = _interval(errors_with_incomplete, n_rep)[1]
        event_misses = counts['event_fails_and_all_definite_correct'] + counts['event_fails_and_false_definite']
        summary = dict(method=method, kappa=1.5 if method == CONSERVATIVE else 1., independent_outer_denominator=n_rep,
                       target_masks_per_dataset=len(truth), **counts,
                       any_false_definite_rate_per_scheduled_replicate=observed_errors/n_rep,
                       scheduled_detected_error_proportion_lower=observed_errors/n_rep,
                       scheduled_detected_error_proportion_upper=errors_with_incomplete/n_rep,
                       mc_exact_95_lower=lower, mc_exact_95_upper=upper,
                       mc_interval_role='complete exact interval' if observed_errors == errors_with_incomplete
                       else 'exact interval envelope over all assignments of incomplete replicates',
                       procedure_incomplete_counts_as_coverage_failure=True,
                       failed_finite_interval_event_with_complete_decisions=event_misses,
                       rate_any_false_given_finite_event_miss=counts['event_fails_and_false_definite']/event_misses if event_misses else '',
                       definite_p05=float(np.quantile(definite, .05)) if len(definite) else '',
                       definite_median=float(np.median(definite)) if len(definite) else '',
                       definite_p95=float(np.quantile(definite, .95)) if len(definite) else '')
        summaries.append(summary)
        for mask, (y, no, unk, bad_y, bad_n) in enumerate(data['frequency'].T.tolist()):
            masks.append(dict(method=method, target_mask=mask, truth_feasible=bool(truth[mask]),
                              items='|'.join(item for i, item in enumerate(evidence['optional_items']) if (mask >> i) & 1),
                              yes=y, no=no, unknown=unk, false_yes=bad_y, false_no=bad_n,
                              false_definite_frequency=(bad_y+bad_n)/n_rep, complete_decision_denominator=y+no+unk,
                              scheduled_outer_denominator=n_rep))
        for metric in ('definite', 'unknown'):
            distributions.extend(dict(method=method, metric=metric, count=k, replicates=v,
                                      scheduled_outer_denominator=n_rep) for k, v in sorted(data[metric].items()))
        for label, frequencies in data['named'].items():
            named_rows.extend(dict(method=method, label=label, state=state, replicates=frequencies[state],
                                   target_mask=evidence['named_query_masks'][label], scheduled_outer_denominator=n_rep)
                              for state in STATES.values())
    table_root = output / 'tables'
    write_csv(table_root / 'decision_error_summary.csv', summaries)
    write_csv(table_root / 'decision_error_by_query.csv', masks)
    write_csv(table_root / 'decision_power_distribution.csv', distributions)
    write_csv(table_root / 'decision_named_state_frequencies.csv', named_rows)
    write_json(output / 'evidence/decision_summary.json', summaries)
    with (table_root / 'decision_error_failed_event_replicates.parquet').open('xb') as stream:
        pq.write_table(pa.Table.from_pylist(failed_event_rows, schema=failed_schema), stream, compression='zstd')
    _figures(output, summaries, results)
    print(json.dumps(summaries, indent=2))


def _figures(output, summary, results):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt

    labels = ('Original', 'Half-width × 1.5')
    colors = ('#2a7282', '#ac5738')
    figure, axis = plt.subplots(figsize=(6, 3.6), layout='constrained')
    for i, (record, color) in enumerate(zip(summary, colors, strict=True)):
        estimate = 100 * record['any_false_definite_rate_per_scheduled_replicate']
        bounds = [100 * record[key] for key in ('mc_exact_95_lower', 'mc_exact_95_upper')]
        axis.errorbar(i, estimate, yerr=[[estimate - bounds[0]], [bounds[1] - estimate]], color=color, fmt='o', capsize=5)
    axis.set(title='Any false definite answer among 1,024 targets\nFrozen empirical Druid bank · 50,000 independent resamples',
             xticks=(0, 1), xticklabels=labels, ylabel='Percent of independent datasets', xlim=(-.5, 1.5))
    axis.set_ylim(bottom=0)
    for ext in ('pdf', 'png'):
        figure.savefig(output / 'figures' / f'fig_round2_decision_error.{ext}', dpi=160)
    plt.close(figure)

    figure, axis = plt.subplots(figsize=(6.5, 3.8), layout='constrained')
    for method, label, color in zip(METHODS, labels, colors, strict=True):
        values = np.array(sorted(results[method]['definite'].items()))
        if len(values):
            axis.plot(values[:, 0], 100 * np.cumsum(values[:, 1]) / values[:, 1].sum(), drawstyle='steps-post', label=label, color=color)
    axis.set(title='Definite decisions per empirical-bank resample', xlabel='Number of definite target answers (maximum 1,024)',
             ylabel='Empirical cumulative percent of evaluable datasets')
    axis.legend(frameon=False)
    for ext in ('pdf', 'png'):
        figure.savefig(output / 'figures' / f'fig_round2_power_tradeoff.{ext}', dpi=160)
    plt.close(figure)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    verify = commands.add_parser('truth')
    verify.add_argument('--native', type=Path, required=True)
    verify.add_argument('--bank', type=Path, required=True)
    verify.add_argument('--fresh-bounds', type=Path, required=True)
    verify.add_argument('--output', type=Path, required=True)
    summary = commands.add_parser('summarize')
    summary.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.action == 'truth':
        build_truth(args.native, args.bank, args.fresh_bounds, args.output)
    else:
        summarize_decisions(args.output)

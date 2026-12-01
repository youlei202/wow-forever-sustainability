"""CP-SAT encodings and independent finite checks for the interval predicates."""

import argparse
from collections import Counter
from fractions import Fraction
from importlib.metadata import version
from itertools import combinations
import json
from math import lcm
from pathlib import Path
import platform
import time

import numpy as np
from ortools.sat.python import cp_model

from stage0 import DRUID, TRIPLE, load_original, write_csv
from wowfs.experiments.co_native_analysis import _domain, finite_bounds
from wowfs.experiments.co_review_check import load_moments, read
from wowfs.paths import atomic_json


ENDPOINTS = ('lower', 'upper')
LABELS = ('cap', 'gain', 'retention')
SOLVER_SEED = 286
TIMEOUT = 20.0


def make_problem(world, moments, bounds, rule, variant):
    domain = _domain(world, variant)
    indices = [moments['domain']['pairs'].index(pair) for pair in domain['pairs']]
    items = tuple(domain['left'] + domain['right'])
    supports = tuple(frozenset(source) for source in domain['supports'])
    history = frozenset(world['history'])
    historical_rows = [i for i, support in enumerate(supports) if support <= history]
    if not historical_rows:
        raise ValueError('The history must activate a row')
    rational = [Fraction(str(w)) for w in world['task_weights']]
    thresholds = (Fraction(rule['retention_mass']), Fraction(rule['gain_mass']))
    denominator = lcm(*(w.denominator for w in (*rational, *thresholds)))
    weights = np.asarray([int(w * denominator) for w in rational])
    rho, rho_g = (int(w * denominator) for w in thresholds)
    selected = {}
    for endpoint in ENDPOINTS:
        selected[endpoint] = {key: bounds[f'{key}_{endpoint}'][:, indices]
                              if key == 'cap' else bounds[f'{key}_{endpoint}'][:, indices][:, :, indices]
                              for key in LABELS}
        if any(np.isnan(values).any() for values in selected[endpoint].values()):
            raise ValueError(f'Undefined {endpoint} bounds')
    for key in LABELS:
        if np.any(selected['lower'][key] > selected['upper'][key]):
            raise ValueError(f'Crossed {key} bounds')
    return items, supports, history, historical_rows, weights, rho, rho_g, selected


class IntervalSolver:
    def __init__(self, problem, endpoint):
        items, supports, history, hrows, weights, rho, rho_g, bounds = problem
        selected = bounds[endpoint]
        self.model = model = cp_model.CpModel()
        self.x = {i: model.new_bool_var(f'published_{i}') for i in items}
        z = [model.new_bool_var(f'active_{i}') for i in range(len(supports))]
        for item in history:
            model.add(self.x[item] == 1)
        for active, support in zip(z, supports, strict=True):
            model.add_bool_and([self.x[i] for i in sorted(support)]).only_enforce_if(active)
            model.add_bool_or([active] + [self.x[i].Not() for i in sorted(support)])
        for c in np.flatnonzero(np.any(selected['cap'] < 0, axis=0)):
            model.add(z[c] == 0)
        usefulness = {i: [] for i in items}
        gain_tasks = []
        for q in range(len(weights)):
            retained_rows = []
            for c, active in enumerate(z):
                prerequisites = [active] + [z[d].Not() for d in np.flatnonzero(selected['retention'][q, c] < 0)]
                useful = model.new_bool_var(f'useful_{q}_{c}')
                model.add_bool_and(prerequisites).only_enforce_if(useful)
                model.add_bool_or([useful] + [literal.Not() for literal in prerequisites])
                retained_rows.append(useful)
            for item in items:
                source = model.new_bool_var(f'covered_{q}_{item}')
                model.add_max_equality(source, [v for v, s in zip(retained_rows, supports, strict=True) if item in s])
                usefulness[item].append(source)
            gain = model.new_bool_var(f'gain_{q}')
            good = [active for c, active in enumerate(z) if np.all(selected['gain'][q, c, hrows] >= 0)]
            if good:
                model.add_max_equality(gain, good)
            else:
                model.add(gain == 0)
            gain_tasks.append(gain)
        for item, tasks in usefulness.items():
            model.add(sum(int(w) * v for w, v in zip(weights, tasks, strict=True)) >= rho).only_enforce_if(self.x[item])
        model.add(sum(int(w) * v for w, v in zip(weights, gain_tasks, strict=True)) >= rho_g)

    def backend(self):
        solver = cp_model.CpSolver()
        solver.parameters.num_search_workers = 1
        solver.parameters.max_time_in_seconds = TIMEOUT
        solver.parameters.random_seed = SOLVER_SEED
        return solver

    def query(self, target):
        self.model.clear_assumptions()
        self.model.add_assumptions([self.x[i] for i in sorted(target)])
        solver = self.backend()
        start = time.perf_counter()
        status = solver.solve(self.model)
        elapsed = time.perf_counter() - start
        witness = sorted(i for i, x in self.x.items() if solver.value(x)) if status in (cp_model.FEASIBLE, cp_model.OPTIMAL) else None
        outcome = 'SAT' if witness is not None else ('UNSAT' if status == cp_model.INFEASIBLE else 'INCOMPLETE')
        if status == cp_model.MODEL_INVALID:
            outcome = 'ERROR'
        return outcome, witness, elapsed, solver.status_name(status)

    def enumerate_publications(self):
        self.model.clear_assumptions()
        item_variables = self.x

        class Collect(cp_model.CpSolverSolutionCallback):
            def __init__(self):
                super().__init__()
                self.publications = set()

            def on_solution_callback(self):
                self.publications.add(frozenset(item for item, x in item_variables.items() if self.value(x)))

        solver = self.backend()
        solver.parameters.enumerate_all_solutions = True
        collector = Collect()
        status = solver.solve(self.model, collector)
        return collector.publications, solver.status_name(status), status in (cp_model.OPTIMAL, cp_model.INFEASIBLE)


def oracle_check(problem, endpoint, publication, *, require_gain=True):
    """Independent direct numeric oracle. It never constructs or calls a solver."""
    _, supports, history, hrows, weights, rho, rho_g, bounds = problem
    active = [i for i, support in enumerate(supports) if support <= publication]
    if not history <= publication or not active:
        return False, {'invalid_publication': True}
    data = bounds[endpoint]
    result = {'active_rows': active, 'cap_margin_by_task': data['cap'][:, active].min(axis=1).tolist(),
              'gain_margin_by_task': data['gain'][:, active][:, :, hrows].min(axis=2).max(axis=1).tolist()}
    ret = data['retention'][:, active][:, :, active].min(axis=2)
    ret_masses = {}
    for item in sorted(publication):
        incident = [j for j, i in enumerate(active) if item in supports[i]]
        margin = ret[:, incident].max(axis=1) if incident else np.full(len(weights), -np.inf)
        ret_masses[item] = int(weights[margin >= 0].sum())
    result['retention_task_mass_scaled'] = ret_masses
    result['required_retention_mass_scaled'] = rho
    result['required_gain_mass_scaled'] = rho_g
    gain_mass = int(weights[np.asarray(result['gain_margin_by_task']) >= 0].sum())
    result['gain_task_mass_scaled'] = gain_mass
    checks = [min(result['cap_margin_by_task']) >= 0, min(ret_masses.values()) >= rho,
              gain_mass >= rho_g or not require_gain]
    result['failed'] = [name for name, passed in zip(('cap', 'retention', 'gain'), checks, strict=True) if not passed]
    return all(checks), result


def oracle_exhaustive(problem):
    items, _, history, _, _, _, _, _ = problem
    optional = sorted(set(items) - history)
    valid = {mode: set() for mode in ENDPOINTS}
    counts = {mode: Counter() for mode in ENDPOINTS}
    for k in range(len(optional) + 1):
        for subset in combinations(optional, k):
            publication = history | frozenset(subset)
            for mode in ENDPOINTS:
                good, details = oracle_check(problem, mode, publication)
                if good:
                    valid[mode].add(publication)
                counts[mode]['|'.join(details['failed']) or 'valid'] += 1
    if not valid['lower'] <= valid['upper']:
        raise ValueError('Direct oracle found inconsistent nested intervals')
    return valid, counts, 2 ** len(optional)


def classify(inner, outer, initial):
    if inner == 'SAT' and outer == 'UNSAT':
        return None, 'ERROR'
    if initial != (True, True):
        return None, 'INVALID_INITIAL' if not initial[1] else 'UNSUPPORTED_INITIAL'
    if inner == 'SAT':
        return 'YES', 'COMPLETE'
    if outer == 'UNSAT':
        return 'NO', 'COMPLETE'
    if inner == 'UNSAT' and outer == 'SAT':
        return 'UNKNOWN', 'COMPLETE'
    return None, 'ERROR' if 'ERROR' in (inner, outer) else 'INCOMPLETE'


def fail_safe_json(value):
    if isinstance(value, float) and not np.isfinite(value):
        return '+infinity' if value > 0 else '-infinity'
    if isinstance(value, list):
        return [fail_safe_json(v) for v in value]
    if isinstance(value, dict):
        return {k: fail_safe_json(v) for k, v in value.items()}
    return value


def check_contract(output, world, moments, bounds, rule, variant, *, block, method, bounds_seconds,
                   include_full_enum, registered=None):
    name = f"{block}__{method}__{world['world_id']}__{variant}"
    family = bounds['manifest']
    build_begin = time.perf_counter()
    problem = make_problem(world, moments, bounds, rule, variant)
    initial = tuple(oracle_check(problem, mode, problem[2], require_gain=False)[0] for mode in ENDPOINTS)
    encode_begin = time.perf_counter()
    solvers = {mode: IntervalSolver(problem, mode) for mode in ENDPOINTS}
    encode_seconds = time.perf_counter() - encode_begin
    build_seconds = time.perf_counter() - build_begin
    started = time.perf_counter()
    valid, counts, publications = oracle_exhaustive(problem)
    oracle_seconds = time.perf_counter() - started
    if not include_full_enum:
        enumerations = {mode: dict(status='not_run', found=None, missing_examples=[], extra_examples=[]) for mode in ENDPOINTS}
    else:
        enumerations = {}
        for mode in ENDPOINTS:
            found, status, complete = solvers[mode].enumerate_publications()
            discrepancies = (valid[mode] - found, found - valid[mode])
            enumerations[mode] = dict(status=status, found=len(found), fully_resolved=complete,
                                      missing_count=len(discrepancies[0]), extra_count=len(discrepancies[1]),
                                      missing_examples=sorted(map(sorted, discrepancies[0]))[:10],
                                      extra_examples=sorted(map(sorted, discrepancies[1]))[:10])
    queries = [(row['query_id'], row['required'], 'registered') for row in world['queries']]
    if world['world_id'] == DRUID and variant == 'base':
        queries.extend(zip(('AB', 'AC', 'BC', 'ABC'), (*combinations(TRIPLE, 2), TRIPLE), ['druid'] * 4, strict=True))
    receipt_queries, rows, timings = [], [], []
    receipt = f'evidence/solver/{name}.json'
    for index, (query_id, requested, cohort) in enumerate(queries):
        target = frozenset(requested)
        result = {mode: solvers[mode].query(target) for mode in ENDPOINTS}
        inner, outer = (result[mode][0] for mode in ENDPOINTS)
        answer, execution = classify(inner, outer, initial)
        want_inner, want_outer = (any(target <= p for p in valid[mode]) for mode in ENDPOINTS)
        expected, expected_execution = classify('SAT' if want_inner else 'UNSAT', 'SAT' if want_outer else 'UNSAT', initial)
        checks = {}
        for mode, (status, witness, _, _) in result.items():
            if witness is not None:
                verified, details = oracle_check(problem, mode, frozenset(witness))
                checks[mode] = dict(witness=witness, valid=verified and target <= set(witness), details=details)
            else:
                checks[mode] = dict(witness=None, solver_report=status,
                                    independently_enumerated_no_witness=not any(target <= p for p in valid[mode]))
        expected_saved = registered.get(query_id) if registered and cohort == 'registered' else None
        matched = (answer, execution) == (expected, expected_execution)
        if expected_saved is not None:
            matched = matched and answer == expected_saved
        matched = matched and all(v.get('valid', True) for v in checks.values())
        row = dict(data_block=block, method=method, catalogue_id=world['world_id'], variant=variant,
                   query_id=query_id, base_query_id=f"{world['world_id']}/{query_id}", cohort=cohort,
                   target_ids=json.dumps(sorted(target)), family_id=family.get('coefficient_sha256'),
                   family_size=family['family_size'], alpha_menu=family['alpha'], sample_size=moments['N'],
                   inner_solver_status=inner, outer_solver_status=outer,
                   inner_backend_status=result['lower'][3], outer_backend_status=result['upper'][3],
                   statistical_answer=answer, execution_status=execution, oracle_expected_answer=expected,
                   saved_answer=expected_saved, passed=matched, witness_path=receipt,
                   certificate_path=receipt, publications_exhaustive=publications)
        rows.append(row)
        receipt_queries.append(dict(result=row, checks=checks))
        timings.append(dict(**row, first_query=index == 0, inner_seconds=result['lower'][2], outer_seconds=result['upper'][2],
                            model_preparation_seconds=build_seconds if index == 0 else None,
                            model_build_seconds=encode_seconds if index == 0 else None,
                            interval_build_seconds=bounds_seconds if index == 0 else None,
                            independent_oracle_seconds=oracle_seconds if index == 0 else None,
                            threads=1, solver_timeout_seconds=TIMEOUT, solver_version=version('ortools')))
    atomic_json(output / receipt, fail_safe_json(dict(oracle_counts=counts, initial=initial, complete_solver_publication_check=enumerations,
                                                     query_receipts=receipt_queries, no_claim_of_backend_proof_file=True)))
    is_complete = all(r['passed'] for r in rows) and all(
        e['status'] == 'not_run' or (e['fully_resolved'] and not e['missing_count'] and not e['extra_count'])
        for e in enumerations.values())
    return rows, timings, dict(contract_id=name, passed=is_complete, oracle_publications=publications,
                               solver_enumerations=enumerations, receipts_file=receipt)


def small_checks():
    items = ('home', 'paired', 'target', 'helper')
    supports = [frozenset(p) for p in (('home', 'paired'), ('target', 'paired'), ('target', 'helper'), ('home', 'helper'))]
    history = frozenset(items[:2])
    zeros = np.zeros((1, 4, 4))
    cap = np.ones((1, 4))
    ret = zeros.copy()
    ret[0, 0, 1] = -1  # Target harms the old source unless a helper can support it.
    ret[0, 3, 2] = -1  # A newly activated comparator can defeat that support.
    ret[0, 2, 2] = -1  # Coverage must include the helper itself, including diagonals.
    gain = zeros - 1
    gain[0, 1, 0] = 0    # An exactly binding gain compared with the history suffices.
    outer = ret.copy()
    outer[0, 3, 2] = 0
    problem = (items, supports, history, [0], np.array([1]), 1, 1,
               {'lower': dict(cap=cap, gain=gain, retention=ret),
                'upper': dict(cap=cap, gain=gain, retention=outer)})
    valid, _, total = oracle_exhaustive(problem)
    matches = {}
    for mode in ENDPOINTS:
        solver = IntervalSolver(problem, mode)
        found, status, complete = solver.enumerate_publications()
        matches[mode] = complete and found == valid[mode]
    target = frozenset(('target',))
    check = classify('INCOMPLETE', 'UNSAT', (True, True)) == ('NO', 'COMPLETE')
    check &= classify('UNSAT', 'SAT', (True, True)) == ('UNKNOWN', 'COMPLETE')
    check &= classify('INCOMPLETE', 'SAT', (True, True)) == (None, 'INCOMPLETE')
    check &= classify('SAT', 'UNSAT', (True, True)) == (None, 'ERROR')
    check &= not valid['lower'] and valid['upper'] == {history | target | {'helper'}}
    return dict(passed=all(matches.values()) and check, checked_publications=total, matches=matches,
                outcome_checks=check, expected_supported=0, expected_possible=1)


def machine():
    core = next((line.split(':', 1)[-1].strip() for line in Path('/proc/cpuinfo').read_text().splitlines()
                 if line.startswith('model name')), None)
    memory = next(line for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemTotal'))
    return dict(host=platform.node(), platform=platform.platform(), processor=core, memory=memory, backend='OR-Tools CP-SAT',
                solver_version=version('ortools'), single_thread=True, time_limit_seconds=TIMEOUT, solver_seed=SOLVER_SEED)


def fresh_run(bundle, out, moment_root):
    _, analysis, worlds = load_original(bundle)
    all_rows, all_timings, validations = [], [], []
    for world in worlds:
        world_id = world['world_id']
        moments_path = moment_root / world_id
        moments = read(moments_path / 'MOMENTS_READABLE.json')
        moments['domain']['pairs'] = list(map(tuple, moments['domain']['pairs']))
        with np.load(moments_path / 'MOMENTS.npz', allow_pickle=False) as archive:
            for key in ('means', 'covariance'):
                if not np.array_equal(archive[key], moments[key]):
                    raise ValueError(f'Fresh moments disagree on {world_id}/{key}')
                moments[key] = archive[key]
        for method in ('bonferroni_t', 'gaussian_max_t'):
            path = out / 'evidence/native_fresh' / world_id / method
            manifest = read(path / 'BOUNDS_MANIFEST.json')
            with np.load(path / 'BOUNDS.npz', allow_pickle=False) as saved:
                bounds = {key: saved[key] for key in saved.files}
            bounds['manifest'] = manifest
            rows, times, validation = check_contract(out, world, moments, bounds, analysis['rule'], 'base',
                                                     block='fresh', method=method, bounds_seconds=manifest.get('elapsed_seconds'),
                                                     include_full_enum=True)
            print(world_id, method, validation['passed'], flush=True)
            all_rows.extend(rows)
            all_timings.extend(times)
            validations.append(validation)
    write_csv(out / 'tables/confidence_solver_validation_fresh.csv', all_rows)
    write_csv(out / 'tables/confidence_solver_runtime_fresh.csv', all_timings)
    atomic_json(out / 'evidence/solver/fresh_summary.json', dict(passed=all(v['passed'] for v in validations), machine=machine(),
                                                               validation=validations, query_count=len(all_rows)))


def old_run(bundle, out):
    native, analysis, worlds = load_original(bundle)
    rule, alpha = analysis['rule'], analysis['alpha_per_unit']
    all_rows, all_timings, validations = [], [], []
    for world in worlds:
        path = native / world['world_id']
        moments = load_moments(path, world)
        started = time.perf_counter()
        bounds = finite_bounds(moments, rule, alpha)
        bounds_seconds = time.perf_counter() - started
        for variant in world['universe_variants']:
            archived = {row['query_id']: row['status'] for row in read(path / variant / 'CONFIDENCE_CERTIFICATES.json')['queries']}
            rows, times, validation = check_contract(out, world, moments, bounds, rule, variant, block='old',
                                                     method='archived_bonferroni_t', bounds_seconds=bounds_seconds,
                                                     include_full_enum=(variant == 'base'), registered=archived)
            print(world['world_id'], variant, validation['passed'], flush=True)
            if variant != world['universe_variants'][0]:
                for row in times:
                    row['interval_build_seconds'] = None  # One event serves both domains.
            all_rows.extend(rows)
            all_timings.extend(times)
            validations.append(validation)
    write_csv(out / 'tables/confidence_solver_validation_old.csv', all_rows)
    write_csv(out / 'tables/confidence_solver_runtime_old.csv', all_timings)
    atomic_json(out / 'evidence/solver/old_summary.json', dict(passed=all(v['passed'] for v in validations), machine=machine(),
                                                             validation=validations, query_count=len(all_rows)))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--small', action='store_true')
    parser.add_argument('--fresh-moments', type=Path)
    args = parser.parse_args()
    (args.output / 'evidence/solver').mkdir(parents=True, exist_ok=True)
    if args.small:
        result = small_checks()
        atomic_json(args.output / 'evidence/solver/small_checks.json', result)
        print(json.dumps(result))
        if not result['passed']:
            raise SystemExit(1)
    elif args.fresh_moments:
        fresh_run(args.bundle, args.output, args.fresh_moments)
    else:
        old_run(args.bundle, args.output)

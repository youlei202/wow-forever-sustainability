"""Paired fixed-sample empirical-bank validation for AISTATS 286."""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
import csv
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import sys
import time
import traceback

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from scipy.stats import beta

# These are hashed Round 1 sources. Keep their import names intact.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'supplement_round1'))
from stats import PRIMARY, _flat_bounds, family_hash, prepare_family

ORIGINAL = 'paired_bonferroni_t_original'
CONSERVATIVE = 'paired_bonferroni_t_halfwidth_x_1p5'
METHODS = (ORIGINAL, CONSERVATIVE)
KAPPA = 1.5
N = 16384
ALPHA = .0025
R = 50000
BLOCK = 500
E_CODE = 2
OUTER_NAMESPACE = 28620261130
PILOT_NAMESPACE = 28620261131
PILOT_R = 100
RULE = {'gain': '0.01', 'gain_mass': '1/2', 'headroom': '0.10',
        'retention_mass': '1/2', 'tolerance': '0.01'}
DRUID = 'co_druid_passive_resources__validation_02'
WORK = {}


def sha(path):
    with Path(path).open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def read(path):
    return json.loads(Path(path).read_text())


def write_json(path, obj):
    with path.open('x') as f:
        json.dump(obj, f, allow_nan=False, ensure_ascii=False, sort_keys=True, indent=2)
        f.write('\n')


def write_csv(path, rows):
    with path.open('x', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(dict.fromkeys(k for row in rows for k in row)))
        writer.writeheader()
        writer.writerows(rows)


def pointer_hash(array):
    return hashlib.sha256(np.ascontiguousarray(array).tobytes()).hexdigest()


def model_data(template):
    with np.load(template, allow_pickle=False) as z:
        bank, truth, ref = z['paired_bank'], z['empirical_bank_mean'], z['reference_indices']
        native_mean, native_factors = z['means'], [z[f'factor_task{q}'] for q in range(len(ref))]
    if bank.shape != (N, 2, 32) or not np.isfinite(bank).all():
        raise ValueError('Frozen empirical-bank data must be complete, finite, and in paired row order')
    if not np.array_equal(bank.mean(axis=0), truth):
        raise ValueError('Frozen finite-bank truth differs from the bank mean')
    family = prepare_family({'means': truth, 'reference_indices': ref}, RULE)
    deterministic = [tuple(map(int, np.flatnonzero(np.all(task.rows == 0, axis=1)))) for task in family]
    return dict(bank=bank, truth=truth, ref=ref, family=family, deterministic=deterministic,
                true_contrasts=tuple(task.rows @ mu for task, mu in zip(family, truth, strict=True)),
                legacy_parameters=dict(n=N, means=native_mean, factors=native_factors, bank_mean=truth,
                    bank_centered=np.ascontiguousarray((bank - truth).transpose(1, 0, 2)),
                    bank_probabilities=np.repeat(1 / len(bank), len(bank))))


def legacy_intervals(mean, cov, family):
    lower, upper, metadata = _flat_bounds(mean, cov, N, family, PRIMARY, ALPHA, 0, 1)
    centers = [task.rows @ mu for task, mu in zip(family, mean, strict=True)]
    return centers, lower, upper, metadata


def widen(centers, lower, upper):
    """Scale original attained half-widths around their common estimator.

    The two exact arithmetic radii are equal. Rounding in production can
    make attained radii differ by a few ulps, so transform each signed radius.
    """
    wider_lo = [c - KAPPA * (c - a) for c, a in zip(centers, lower, strict=True)]
    wider_hi = [c + KAPPA * (b - c) for c, b in zip(centers, upper, strict=True)]
    for a, b, a2, b2 in zip(lower, upper, wider_lo, wider_hi, strict=True):
        if not (np.all(a2 <= a) and np.all(b <= b2)):
            raise AssertionError('Some widened endpoints shrink the original interval')
    return wider_lo, wider_hi


def inflation(centers, lower, upper, truth):
    """Maximum ratio to original half-width, with both zero-width cases explicit."""
    ratios = []
    for c, a, b, t in zip(centers, lower, upper, truth, strict=True):
        error = np.abs(c - t)
        width = .5 * (b - a)
        ratio = np.where(error == 0, 0., np.inf)
        np.divide(error, width, out=ratio, where=width > 0)
        ratios.append(ratio)
    longest = max(float(np.max(row)) for row in ratios)
    return longest


def r1_chunk(first, last):
    from stats_calibration import OUTER_SEEDS, outer_dataset

    rows = []
    data = WORK
    for rep in range(first, last):
        expected = data['r1_records'][rep]
        mean, cov, _ = outer_dataset('E', rep, data['legacy_parameters'], OUTER_SEEDS)
        if pointer_hash(mean) != expected['sample_mean_sha256'] or pointer_hash(cov) != expected['sample_covariance_sha256']:
            raise RuntimeError(f'Round 1 dataset hash mismatch at replicate {rep}')
        centers, lo, hi, meta = legacy_intervals(mean, cov, data['family'])
        wlo, whi = widen(centers, lo, hi)
        observed_failed = sum(int(np.count_nonzero((t < a) | (t > b)))
                              for t, a, b in zip(data['true_contrasts'], lo, hi, strict=True))
        wide_failed = sum(int(np.count_nonzero((t < a) | (t > b)))
                          for t, a, b in zip(data['true_contrasts'], wlo, whi, strict=True))
        if observed_failed != expected['failed_contrasts']:
            raise RuntimeError(f'Round 1 failure count mismatch at replicate {rep}')
        rows.append(dict(replicate_id=rep, seed_namespace=OUTER_SEEDS,
                         required_inflation=inflation(centers, lo, hi, data['true_contrasts']),
                         original_missed_contrasts=observed_failed,
                         halfwidth_x_1p5_missed_contrasts=wide_failed,
                         zero_se_count=sum(z['zero_sample_variance'] for z in meta),
                         sample_mean_sha256=expected['sample_mean_sha256'],
                         sample_covariance_sha256=expected['sample_covariance_sha256']))
    return rows


def r1_audit(report, round1, workers):
    global WORK
    template = round1 / 'evidence/coverage_template.npz'
    protocol = read(round1 / 'coverage_protocol.json')
    WORK = model_data(template)
    if sha(template) != protocol['template_sha256'] or family_hash(WORK['family']) != protocol['family_id']:
        raise ValueError('Round 1 bank or contrast family does not match its sealed manifest')
    records = pq.read_table(round1 / 'tables/coverage_replicates.parquet',
                            filters=[('dgp_id', '=', 'E'), ('method', '=', PRIMARY)]).to_pylist()
    if len(records) != 5000 or {r['replicate'] for r in records} != set(range(5000)):
        raise ValueError('Round 1 DGP E primary cohort must be the entire 5,000 frozen datasets')
    WORK['r1_records'] = {r['replicate']: r for r in records}
    started = time.perf_counter()
    with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context('fork')) as pool:
        futures = [pool.submit(r1_chunk, i, i + 100) for i in range(0, 5000, 100)]
        rows = [row for future in futures for row in future.result()]
    scores = np.asarray([r['required_inflation'] for r in rows])
    failed = sum(bool(r['original_missed_contrasts']) for r in rows)
    widened_failures = sum(bool(r['halfwidth_x_1p5_missed_contrasts']) for r in rows)
    quantiles = (0.99, 0.995, 0.9975, 0.999, 1.0)
    q = np.quantile(scores, quantiles, method='linear')
    gate = failed == 19 and widened_failures == 0 and abs(float(q[-1]) - 1.405) <= .001
    write_csv(report / 'tables/round1_kappa_selection.csv', rows)
    write_csv(report / 'tables/round1_kappa_selection_quantiles.csv', [
        dict(quantile=key, required_inflation=float(value), scope='Round 1 development only')
        for key, value in zip(quantiles, q, strict=True)])
    summary = dict(status='PASS' if gate else 'STOP', scope='Round 1 development-only replay',
                   round1_namespace=28620261120, n=N, repetitions=len(rows), kappa=KAPPA,
                   family_hash=protocol['family_id'], template_sha256=sha(template),
                   compared_moment_hashes=10000, original_failure_count=failed,
                   widened_failure_count=widened_failures, quantile_method='linear',
                   quantiles={str(key): float(value) for key, value in zip(quantiles, q, strict=True)},
                   maximum_required_inflation=float(q[-1]), elapsed_seconds=time.perf_counter() - started)
    write_json(report / 'evidence/round1_kappa_gate.json', summary)
    print(json.dumps(summary), flush=True)
    if not gate:
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=['round1-audit'])
    parser.add_argument('--round1', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--workers', type=int, default=16)
    args = parser.parse_args()
    r1_audit(args.report, args.round1, args.workers)


if __name__ == '__main__':
    main()

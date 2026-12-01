"""Replayable whole-row bootstrap, paired intervals and exhaustive target decisions."""

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import fcntl
import multiprocessing
import os
from pathlib import Path
import time

import numpy as np

from r3_common import (BANKS, CHUNK, COUNTS, FORMAL, METHODS, N, PILOT, PILOT_R, RULE, MenuDomain,
                       array_sha, family_hash, legacy_intervals, prepare_family, read, require, reshape,
                       rng_for, save_json, save_npz, sha, target_counts, verify_files, verify_freeze, widen)


class Experiment:
    def __init__(self, report, inputs, label):
        manifest = read(report / 'bank_manifest.json')
        bank = manifest['banks'][label]
        self.menu = bank['menu']
        self.domain = MenuDomain(bank)
        path = inputs / bank['traces_path']
        require(sha(path) == bank['traces_sha256'], 'Paired array changed')
        with np.load(path, allow_pickle=False) as archive:
            self.bank = archive['dps']
        truth = read(report / f'truth/{label}.json')
        require(truth['menu'] == self.menu and truth['traces_sha256'] == bank['traces_sha256']
                and truth['target_order_sha256'] == sha(report / f'truth/{label}_targets.csv'),
                'Truth does not match the bank or target order')
        self.order_sha = truth['target_order_sha256']
        self.truth = np.asarray(truth['target_truth'], dtype=bool)
        self.true_contrasts = np.asarray(truth['contrast_truth'], dtype=np.float64)
        self.family = prepare_family({'means': self.bank[0], 'reference_indices': bank['reference_indices']}, RULE)
        require(family_hash(self.family) == bank['contrast_sha256']
                and sum(len(q.rows) for q in self.family) == self.true_contrasts.size == bank['contrast_count']
                and self.truth.size == self.domain.target_count, 'Target or contrast universe changed')

    def evaluate(self, rep, namespace, *, return_bounds=False):
        indices = rng_for(namespace, self.menu, rep).integers(0, len(self.bank), N, dtype=np.int64)
        sample = self.bank[indices]
        mean = sample.mean(axis=0)
        cov = np.stack([np.cov(task, rowvar=False, ddof=1) for task in sample.transpose(1, 0, 2)])
        centers, lo, hi, metadata = legacy_intervals(mean, cov, self.family)
        wlo, whi = widen(centers, lo, hi)
        endpoints, codes, misses, counts = [], [], [], []
        for lower, upper in ((lo, hi), (wlo, whi)):
            require(np.isfinite(lower).all() and np.isfinite(upper).all(),
                    f'{self.menu}/{rep}: nonfinite interval; Round 2 procedure incomplete')
            outside = (self.true_contrasts < lower) | (self.true_contrasts > upper)
            endpoint = reshape(self.family, lower, upper)
            verdicts = self.domain.classify(endpoint)
            codes.append(verdicts)
            misses.append(outside.ravel())
            counts.append(target_counts(verdicts, self.truth))
            endpoints.append(endpoint)
        misses = np.asarray(misses, dtype=bool)
        nesting = [np.min(np.asarray(lo) - wlo), np.min(np.asarray(whi) - hi)]
        row = dict(replicate_id=np.int32(rep), sample_index_sha256=array_sha(indices),
                   mean_sha256=array_sha(mean), covariance_sha256=array_sha(cov),
                   missed_contrast_counts=misses.sum(axis=1).astype(np.int32),
                   missed_contrast_bits=np.packbits(misses, axis=1, bitorder='little'),
                   minimum_nesting_slack=np.asarray(nesting), labels=np.asarray(codes, dtype=np.int8),
                   counts=np.asarray(counts, dtype=np.int32),
                   zero_sample_variance=np.int32(sum(task['zero_sample_variance'] for task in metadata)))
        return (row, endpoints) if return_bounds else row


EXPERIMENT = None


def chunk(path, start, stop, namespace, freeze_hash):
    rows = [EXPERIMENT.evaluate(i, namespace) for i in range(start, stop)]
    arrays = {key: np.asarray([row[key] for row in rows]) for key in rows[0]}
    save_npz(path, **arrays, methods=METHODS, count_names=COUNTS, menu=EXPERIMENT.menu,
             namespace=namespace, freeze_sha256=freeze_hash, target_order_sha256=EXPERIMENT.order_sha)
    return start


def confirm_shard(path, start, stop, namespace, identity, menu):
    with np.load(path, allow_pickle=False) as z:
        require(str(z['namespace']) == namespace and str(z['freeze_sha256']) == identity
                and str(z['menu']) == menu and np.array_equal(z['replicate_id'], np.arange(start, stop))
                and tuple(z['methods']) == METHODS and str(z['target_order_sha256']) == EXPERIMENT.order_sha,
                f'Existing shard belongs to a different run: {path.name}')


def execute(args):
    global EXPERIMENT
    label, report = args.bank, args.report
    start = time.perf_counter()
    if args.phase == 'formal':
        design, identity = verify_freeze(report, args.inputs)
        n_rep, namespace, block = design['R'], FORMAL, CHUNK
    else:
        require(not (report / 'preregistration.json').exists(), 'Pilot is closed after preregistration')
        manifest = read(report / 'bank_manifest.json')
        verify_files(args.inputs, manifest['source_files'])
        identity, n_rep, namespace, block = 'PILOT_ONLY', PILOT_R, PILOT, PILOT_R
    folder = report / ('pilot' if args.phase == 'pilot' else 'records') / label
    folder.mkdir(exist_ok=True, parents=True)
    EXPERIMENT = Experiment(report, args.inputs, label)
    with (folder / '.run.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        clock = time.perf_counter()
        missing = []
        for first in range(0, n_rep, block):
            last = min(first + block, n_rep)
            path = folder / f'{first:05d}-{last-1:05d}.npz'
            if path.exists():
                confirm_shard(path, first, last, namespace, identity, EXPERIMENT.menu)
            else:
                missing.append((path, first, last, namespace, identity))
        if args.phase == 'pilot':
            require(len(missing) == 1, 'Pilot for this bank already exists')
            chunk(*missing[0])
        elif missing:
            with ProcessPoolExecutor(max_workers=args.workers, mp_context=multiprocessing.get_context('fork')) as pool:
                futures = [pool.submit(chunk, *job) for job in missing]
                for completed in as_completed(futures):
                    completed.result()
        receipt = folder / 'execution.json'
        if not receipt.exists():
            save_json(receipt, dict(phase=args.phase, menu=EXPERIMENT.menu, R=n_rep, namespace=namespace,
                                    freeze_sha256=identity, workers=1 if args.phase == 'pilot' else args.workers,
                                    completed_shards=len(range(0,n_rep,block)), resumed_shards=len(range(0,n_rep,block))-len(missing),
                                    sampling_through_disk_seconds=time.perf_counter()-clock,
                                    total_seconds=time.perf_counter()-start))
        print(f'{label} {args.phase}: {n_rep} datasets written', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=['pilot','formal'])
    parser.add_argument('--bank', choices=BANKS, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--inputs', type=Path, required=True)
    parser.add_argument('--workers', type=int, default=16)
    execute(parser.parse_args())

"""Recompute errors and power from saved labels, and replay frozen IDs and rare misses."""

import argparse
import csv
from fractions import Fraction
import gzip
import json
from pathlib import Path

import numpy as np
from scipy.stats import beta, binomtest

from r3_common import (ALPHA, BANKS, CHUNK, COUNTS, FORMAL, METHODS, N, PILOT, REGISTRY, RULE,
                       TAIL, read, require, save_csv, save_json, verify_freeze)
from r3_run import Experiment
from confidence_solver import make_problem, oracle_exhaustive


def cp(k, n, tail):
    lo = float(beta.ppf(tail, k, n-k+1)) if k else 0.
    hi = float(beta.ppf(1-tail, k+1, n-k)) if k < n else 1.
    check = binomtest(k, n).proportion_ci(confidence_level=1-2*tail, method='exact')
    np.testing.assert_allclose([lo,hi], [check.low,check.high], rtol=0, atol=2e-11)
    return lo, hi


def direct_labels(world, bank, endpoints, domain):
    moments = {'domain': {'pairs': list(map(tuple, bank['layout']['pairs']))}}
    problem = make_problem(world, moments, endpoints, RULE, 'base')
    valid, _, total = oracle_exhaustive(problem)
    require(total == domain.target_count, 'Direct oracle did not visit every publication')
    inner, outer = [], []
    for mode, dest in [('lower',inner),('upper',outer)]:
        masks = [domain.target_mask(s) for s in valid[mode]]
        dest.extend(any((p & t) == t for p in masks) for t in range(domain.target_count))
    return np.where(inner, 1, np.where(outer, 0, -1)).astype(np.int8)


def check_truth(report, bank, exp):
    truth = read(report / f'truth/{bank["class_name"]}.json')
    # Independent exact sum using unique binary64 values and multiplicities.
    for q, row in enumerate(truth['exact_mean']):
        for i, value in enumerate(row):
            unique, counts = np.unique(exp.bank[:,q,i], return_counts=True)
            exact = sum(Fraction.from_float(float(v))*int(n) for v,n in zip(unique,counts,strict=True))
            require(exact == len(exp.bank)*Fraction(value), 'Exact finite-bank mean changed')
    valid = truth['valid_publication_masks']
    with (report / f'truth/{bank["class_name"]}_targets.csv').open() as stream:
        rows = list(csv.DictReader(stream))
    require(len(rows) == len(exp.truth) == bank['target_count'], 'Incomplete target table')
    for mask, row in enumerate(rows):
        require(int(row['target_mask']) == mask and row['items'] == '|'.join(sorted(exp.domain.names(mask)))
                and bool(int(row['feasible'])) == exp.truth[mask] == any((p & mask) == mask for p in valid),
                'Target membership, mask order or exact truth differs')


def audit_bank(report, inputs, out, label):
    design, identity = verify_freeze(report, inputs)
    n = design['R']
    bank = read(report / 'bank_manifest.json')['banks'][label]
    exp = Experiment(report, inputs, label)
    check_truth(report, bank, exp)
    truth = exp.truth
    nt = len(truth)
    p = int(truth.sum())
    counts_by_target = np.zeros((2,3,nt), dtype=np.int64)  # axis 1 = NO, UNKNOWN, YES
    events = np.zeros((2,4), dtype=np.int64)  # miss, any false YES, any false NO, any false definite
    misses_by_method = [[], []]
    transitions = np.zeros((3,3), dtype=np.int64)
    n_zero = 0
    min_slack = np.full(2, np.inf)
    folder = report / 'records' / label
    receipt = read(folder / 'execution.json')
    require(receipt['R'] == n and receipt['namespace'] == FORMAL and receipt['freeze_sha256'] == identity,
            'Formal execution receipt mismatch')
    paths = [folder / f'{s:05d}-{min(s+CHUNK,n)-1:05d}.npz' for s in range(0,n,CHUNK)]
    require(set(paths) == set(folder.glob('*.npz')), 'Unexpected, missing or duplicate shard')
    with np.load(next((report / 'pilot' / label).glob('*.npz')), allow_pickle=False) as pilot:
        require(str(pilot['namespace']) == PILOT, 'Pilot identity mismatch')
        pilot_hashes = set(pilot['sample_index_sha256'].tolist())
    digests, ids = set(), []
    rep_fields = ['menu','replicate_id','c','joint_failure','missed_contrasts','any_false_yes',
                  'any_false_no','any_false_definite','yes','no','unknown']
    out.mkdir(exist_ok=True, parents=True)
    with gzip.open(out / 'replicate_metrics.csv.gz', 'xt', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(rep_fields)
        for first, path in zip(range(0,n,CHUNK), paths, strict=True):
            with np.load(path, allow_pickle=False) as z:
                rid = z['replicate_id']
                require(np.array_equal(rid,np.arange(first,min(first+CHUNK,n))) and str(z['menu']) == bank['menu']
                        and str(z['freeze_sha256']) == identity and tuple(z['methods']) == METHODS
                        and str(z['namespace']) == FORMAL and tuple(z['count_names']) == COUNTS
                        and str(z['target_order_sha256']) == exp.order_sha, 'Incorrect shard or paired identifiers')
                ids.extend(rid.tolist())
                ds = z['sample_index_sha256'].tolist()
                require(len(set(ds)) == len(ds) and not digests.intersection(ds)
                        and not pilot_hashes.intersection(ds), 'Repeated or pilot sample indices')
                digests.update(ds)
                for key in ('sample_index_sha256','mean_sha256','covariance_sha256'):
                    hashes = z[key]
                    require(hashes.shape == rid.shape and np.all(np.char.str_len(hashes) == 64),
                            'Both methods must share one sample and one pair of moment digests')
                lab = z['labels']
                require(lab.shape == (len(rid),2,nt) and lab.dtype == np.int8
                        and np.isin(lab, [-1,0,1]).all(), 'Missing or invalid target verdict')
                require(not np.any((lab[:,1] != 0) & (lab[:,1] != lab[:,0])), 'Definite sets are not nested')
                transitions += np.bincount(((lab[:,0]+1)*3 + (lab[:,1]+1)).ravel(), minlength=9).reshape(3,3)
                bits = np.unpackbits(z['missed_contrast_bits'], axis=2, bitorder='little')
                require(bits.shape[:2] == (len(rid),2) and bits.shape[2] >= bank['contrast_count']
                        and not bits[:,:,bank['contrast_count']:].any(), 'Miss mask padding or shape differs')
                bits = bits[:,:,:bank['contrast_count']]
                missed = bits.sum(axis=2)
                require(np.array_equal(missed,z['missed_contrast_counts'])
                        and not np.any(bits[:,1] > bits[:,0]), 'Conservative misses outside original misses')
                slack = z['minimum_nesting_slack']
                require(slack.shape == (len(rid),2) and np.isfinite(slack).all() and (slack >= 0).all(),
                        'Widening shrank a recorded endpoint')
                min_slack = np.minimum(min_slack, slack.min(axis=0))
                n_zero += int(z['zero_sample_variance'].sum())
                saved = z['counts']
                for j, method in enumerate(METHODS):
                    observed = lab[:,j]
                    yes, no, unknown = observed == 1, observed == -1, observed == 0
                    fy = yes[:,~truth].sum(axis=1)
                    fn = no[:,truth].sum(axis=1)
                    wrong = (fy+fn) != 0
                    recomputed = np.column_stack((yes.sum(1),no.sum(1),unknown.sum(1),fy,fn,wrong,
                        yes[:,truth].sum(1),no[:,~truth].sum(1),unknown[:,truth].sum(1),unknown[:,~truth].sum(1)))
                    require(np.array_equal(recomputed,saved[:,j,:]), 'Recomputed error/power counters differ')
                    cover_failure = missed[:,j] > 0
                    require(not (wrong & ~cover_failure).any(), 'Covered contrast family produced a wrong verdict')
                    events[j] += [cover_failure.sum(),(fy>0).sum(),(fn>0).sum(),wrong.sum()]
                    misses_by_method[j].extend(map(int,rid[cover_failure]))
                    for code, flags in zip(range(3),(no,unknown,yes), strict=True):
                        counts_by_target[j,code] += flags.sum(0)
                    for k, rep in enumerate(rid):
                        writer.writerow([bank['menu'],int(rep),method,int(cover_failure[k]),int(missed[k,j]),
                            int(fy[k]>0),int(fn[k]>0),int(wrong[k]),*map(int,recomputed[k,:3])])
    require(ids == list(range(n)) and len(digests) == n and np.all(counts_by_target.sum(1) == n),
            'Incomplete fixed cohort or target denominator')

    world = next(w for w in map(json.loads,(inputs / REGISTRY).read_text().splitlines()) if w['world_id'] == bank['menu'])
    fixed = design['replay_ids']
    rare = misses_by_method[1][:design['primary_failure_replay_cap']]
    replayed = sorted(set(fixed + rare))
    for rep in replayed:
        regenerated, endpoints = exp.evaluate(rep, FORMAL, return_bounds=True)
        with np.load(paths[rep//CHUNK],allow_pickle=False) as z:
            for key, value in regenerated.items():
                require(np.array_equal(value,z[key][rep%CHUNK]), f'Replay mismatch on {label}/{rep}/{key}')
        for j, bounds in enumerate(endpoints):
            independent = direct_labels(world, bank, bounds, exp.domain)
            require(np.array_equal(independent, regenerated['labels'][j]), f'Independent endpoint oracle mismatch {label}/{rep}')

    cov_rows, err_rows, power_rows, target_rows = [], [], [], []
    for j, c in enumerate(METHODS):
        k, fy, fn, wrong = map(int, events[j])
        tail = TAIL if j == 1 else .025
        lo, hi = cp(k,n,tail)
        conclusion = ('SUPPORTED' if hi <= ALPHA else 'UNDERCOVERAGE' if lo > ALPHA else 'INCONCLUSIVE') if j else 'DESCRIPTIVE'
        base = dict(bank=label, menu=bank['menu'], R=n, c=c)
        cov_rows.append(dict(**base, joint_failures=k, joint_failure_rate=k/n, mc_lower=lo, mc_upper=hi,
            mc_confidence_per_bank=1-2*tail, mc_scope='three-bank simultaneous at least 95%' if j else 'pointwise 95%',
            alpha_stat=ALPHA, coverage_conclusion=conclusion, wrong_definite_datasets=wrong))
        err_rows.append(dict(**base,targets_per_dataset=nt,any_false_yes_datasets=fy,any_false_no_datasets=fn,
            any_false_definite_datasets=wrong,any_false_yes_rate=fy/n,any_false_no_rate=fn/n,any_false_definite_rate=wrong/n,
            covered_with_wrong_definite=0))
        no, unk, yes = counts_by_target[j]
        rates = [yes[truth]/n, no[~truth]/n]
        def average(values):
            return float(np.mean(values)) if len(values) else None
        pos = rates[0]
        power_rows.append(dict(**base,true_feasible_targets=p,true_infeasible_targets=nt-p,
            positive_confirmation=average(pos),negative_confirmation=average(rates[1]),
            unknown_true_feasible=average(unk[truth]/n),unknown_true_infeasible=average(unk[~truth]/n),
            min_target_positive_confirmation=float(pos.min()) if p else None,
            median_target_positive_confirmation=float(np.median(pos)) if p else None,
            max_target_positive_confirmation=float(pos.max()) if p else None))
        for mask in range(nt):
            target_rows.append(dict(**base,target_mask=mask,items='|'.join(sorted(exp.domain.names(mask))),
                truth_feasible=int(truth[mask]),yes_count=int(yes[mask]),no_count=int(no[mask]),unknown_count=int(unk[mask]),
                yes_rate=yes[mask]/n,no_rate=no[mask]/n,unknown_rate=unk[mask]/n))
    save_csv(out / 'target_power.csv', target_rows)
    save_json(out / 'results.json',dict(coverage=cov_rows,decision=err_rows,power=power_rows))
    save_json(out / 'audit.json',dict(audit_status='PASS', execution_status='COMPLETE',menu=bank['menu'],R=n,
                  unique_formal_ids=len(ids), unique_formal_index_digests=len(digests), pilot_hash_overlap=0,
                  target_labels_audited=2*n*nt, within_dataset_moment_pairs=n, minimum_nesting_slack=min_slack.tolist(),
                  transition_matrix_original_to_widened=transitions.tolist(),transition_axis=['NO','UNKNOWN','YES'],
                  exact_atom_means_verified=True, contrast_family_sha256=bank['contrast_sha256'],
                  zero_sample_variance_total=n_zero, original_failure_ids=misses_by_method[0],
                  conservative_failure_ids=misses_by_method[1],fixed_replays=fixed,rare_replays=rare,
                  unique_replays=replayed, independent_direct_endpoint_queries_per_replay=2*nt,
                  joint_covered_with_wrong_definite=0,formal_namespaces_disjoint_from_pilot=True))
    print(f'{label}: audit PASS on {n} datasets, {len(replayed)} independent endpoint replays', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('report','inputs','out'):
        parser.add_argument('--'+name, type=Path, required=True)
    parser.add_argument('--bank', choices=BANKS, required=True)
    args = parser.parse_args()
    audit_bank(args.report, args.inputs, args.out, args.bank)

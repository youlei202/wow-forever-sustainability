"""Reconstruct the numerical report and check the cross-bank evidence from shipped records."""

import argparse
import csv
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

import numpy as np
from scipy.stats import beta

from r3_common import ALPHA, BANKS, CHUNK, FORMAL, METHODS, TAIL, read, require, save_csv, save_json, sha


def percent(x, digits=2):
    if x is None:
        return 'N/A'
    number = (Decimal(str(x)) * 100).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
    return f'{number:.{digits}f}%'


def put_text(path, data):
    with path.open('x') as out:
        out.write(data.strip() + '\n')


def crosscheck(report, audit, bank, seen_streams, pilot_streams):
    label = bank['class_name']
    receipt = read(audit / label / 'audit.json')
    results = read(audit / label / 'results.json')
    n = read(report / 'preregistration.json')['R']
    require(receipt['execution_status'] == 'COMPLETE' and receipt['audit_status'] == 'PASS'
            and receipt['R'] == n, 'Per-bank evidence receipt incomplete')
    truth = np.asarray(read(report / f'truth/{label}.json')['target_truth'], dtype=bool)
    frequencies = np.zeros((2,3,len(truth)), dtype=np.int64)
    k = np.zeros(2,dtype=int)
    errors = np.zeros((2,3),dtype=int)
    paths = sorted((report / 'records' / label).glob('*.npz'))
    require(len(paths) == len(range(0,n,CHUNK)), 'Missing expanded record shard')
    for first, path in zip(range(0,n,CHUNK), paths, strict=True):
        with np.load(path,allow_pickle=False) as z:
            ids = z['replicate_id']
            require(np.array_equal(ids,np.arange(first,min(first+CHUNK,n))) and str(z['namespace']) == FORMAL
                    and str(z['menu']) == bank['menu'], 'Wrong bank, stream or ordering')
            streams = z['sample_index_sha256'].tolist()
            require(len(set(streams)) == len(streams) and not seen_streams.intersection(streams)
                    and not pilot_streams.intersection(streams), 'Sample-index collision between banks or phases')
            seen_streams.update(streams)
            labels = z['labels']
            k += np.any(z['missed_contrast_bits'] != 0,axis=2).sum(axis=0)
            for j in range(len(METHODS)):
                a = labels[:,j]
                fy = (a[:,~truth] == 1).any(axis=1)
                fn = (a[:,truth] == -1).any(axis=1)
                errors[j] += [fy.sum(),fn.sum(),(fy|fn).sum()]
                for code in (-1,0,1):
                    frequencies[j,code+1] += (a == code).sum(axis=0)
    with (audit / label / 'target_power.csv').open() as stream:
        rows = list(csv.DictReader(stream))
    require(len(rows) == 2*len(truth), 'Incomplete per-target power table')
    for j,c in enumerate(METHODS):
        coverage, decision, power = (results[key][j] for key in ('coverage','decision','power'))
        expected = list(map(int,errors[j]))
        for row in (coverage,decision,power):
            require(row['R'] == n and row['c'] == c and row['menu'] == bank['menu'], 'Unpaired summary row')
        require(coverage['joint_failures'] == k[j] and coverage['wrong_definite_datasets'] == expected[2]
                and expected == [decision[x] for x in ('any_false_yes_datasets','any_false_no_datasets','any_false_definite_datasets')],
                'Event summary differs from raw records')
        tail = TAIL if j else .025
        upper = 1 if k[j] == n else beta.ppf(1-tail,k[j]+1,n-k[j])
        lower = 0 if not k[j] else beta.ppf(tail,k[j],n-k[j]+1)
        require(coverage['mc_upper'] == upper and coverage['mc_lower'] == lower, 'CP endpoints differ')
        conclusion = ('SUPPORTED' if upper <= ALPHA else 'UNDERCOVERAGE' if lower > ALPHA else 'INCONCLUSIVE') if j else 'DESCRIPTIVE'
        require(coverage['coverage_conclusion'] == conclusion, 'MC decision changed')
        no, unk, yes = frequencies[j]
        for mask, item in enumerate(rows[j*len(truth):(j+1)*len(truth)]):
            require(int(item['target_mask']) == mask and int(item['truth_feasible']) == truth[mask]
                    and float(item['c']) == c and int(item['yes_count']) == yes[mask]
                    and int(item['no_count']) == no[mask] and int(item['unknown_count']) == unk[mask],
                    'Stored target-level frequencies differ')
        for field, counts, group in (('positive_confirmation',yes,truth), ('negative_confirmation',no,~truth),
                ('unknown_true_feasible',unk,truth), ('unknown_true_infeasible',unk,~truth)):
            if group.any():
                np.testing.assert_allclose(power[field], int(counts[group].sum())/(n*int(group.sum())), rtol=0,atol=2e-15)
            else:
                require(power[field] is None,'Absent truth group must give N/A')
    return results, receipt, rows


def write_table(out, name, rows, columns):
    save_csv(out / name, [{field: row[field] for field in columns.split()} for row in rows])


def md_table(headers, rows):
    return '\n'.join(['| ' + ' | '.join(headers) + ' |', '| ' + ' | '.join(['---']*len(headers)) + ' |',
                       *['| ' + ' | '.join(map(str,row)) + ' |' for row in rows]])


def collect(report, audit, out):
    out.mkdir(exist_ok=True, parents=True)
    design = read(report / 'preregistration.json')
    banks = read(report / 'bank_manifest.json')['banks']
    identity = sha(report / 'preregistration.json')
    require((report / 'preregistration.sha256').read_text().split()[0] == identity, 'Preregistration changed')
    seen, pilot = set(), set()
    for label in BANKS:
        with np.load(next((report / 'pilot' / label).glob('*.npz')),allow_pickle=False) as z:
            pilot.update(z['sample_index_sha256'].tolist())
    cov, err, power, target, audits = [], [], [], [], []
    for label in BANKS:
        result, receipt, rows = crosscheck(report,audit,banks[label],seen,pilot)
        cov.extend(result['coverage'])
        err.extend(result['decision'])
        power.extend(result['power'])
        target.extend(rows)
        audits.append(receipt)
    coverage_cols = 'bank menu R c joint_failures joint_failure_rate mc_lower mc_upper mc_confidence_per_bank mc_scope alpha_stat coverage_conclusion wrong_definite_datasets'
    write_table(out,'coverage_summary.csv',cov,coverage_cols)
    write_table(out,'decision_summary.csv',err,'bank menu R c targets_per_dataset any_false_yes_datasets any_false_no_datasets any_false_definite_datasets any_false_yes_rate any_false_no_rate any_false_definite_rate covered_with_wrong_definite')
    write_table(out,'power_summary.csv',power,'bank menu R c true_feasible_targets true_infeasible_targets positive_confirmation negative_confirmation unknown_true_feasible unknown_true_infeasible min_target_positive_confirmation median_target_positive_confirmation max_target_positive_confirmation')
    save_csv(out/'target_power.csv',target)
    primary = [r for r in cov if r['c']==1.5]
    original = [r for r in cov if r['c']==1.]
    all_pass = all(r['coverage_conclusion']=='SUPPORTED' for r in primary)
    overall = 'ALL_THREE_SUPPORTED' if all_pass else 'NOT_ALL_THREE_SUPPORTED'
    status = dict(execution_status='COMPLETE',audit_status='PASS',coverage_conclusion=overall,
                  by_bank={r['bank']:r['coverage_conclusion'] for r in primary},freeze_sha256=identity,
                  R_per_bank=design['R'],unique_formal_sample_index_digests=len(seen),
                  distinct_pilot_sample_index_digests=len(pilot))
    save_json(out/'STATUS.json',status)
    n = design['R']
    heads = ['Menu','R','Joint failures','Failure rate','Adjusted exact MC interval','Decision','Datasets with a wrong definite verdict']
    ct = md_table(heads,[[r['menu'],r['R'],r['joint_failures'],percent(r['joint_failure_rate'],3),
                    f"[{percent(r['mc_lower'],4)}, {percent(r['mc_upper'],4)}]",r['coverage_conclusion'],r['wrong_definite_datasets']] for r in primary])
    comp = md_table(['Bank','Joint failures / R','Failure rate','Pointwise exact 95% MC interval','Interpretation'],
        [[r['bank'],f"{r['joint_failures']} / {n}",percent(r['joint_failure_rate'],3),
          f"[{percent(r['mc_lower'],4)}, {percent(r['mc_upper'],4)}]",r['coverage_conclusion']] for r in original])
    pt = md_table(['Bank','c','Feasible / infeasible targets','YES given feasible','NO given infeasible',
                   'UNKNOWN given feasible','UNKNOWN given infeasible','Per-feasible-target YES rate (min / median / max)'],
        [[p['bank'],p['c'],f"{p['true_feasible_targets']} / {p['true_infeasible_targets']}",
          *[percent(p[k],3) for k in ('positive_confirmation','negative_confirmation','unknown_true_feasible','unknown_true_infeasible')],
          ' / '.join(percent(p[k],3) for k in ('min_target_positive_confirmation','median_target_positive_confirmation','max_target_positive_confirmation'))] for p in power])
    et = md_table(['Bank','c','R','Any false YES','Any false NO','Any wrong definite verdict'],
        [[r['bank'],r['c'],r['R'],r['any_false_yes_datasets'],r['any_false_no_datasets'],r['any_false_definite_datasets']] for r in err])
    effective = md_table(['Bank','Native seed IDs, inclusive','Task IDs','Policy','Configurations','Contrasts','Targets'],
        [[label,f"{b['seed_ids']['start_inclusive']}–{b['seed_ids']['stop_exclusive']-1}",
          ', '.join(b['layout']['task_ids']),', '.join(b['policies']),b['shape'][-1],b['contrast_count'],b['target_count']]
         for label in BANKS for b in [banks[label]]])
    pairs = [(power[i],power[i+1]) for i in range(0,len(power),2)]
    changes = [f"from {percent(p['positive_confirmation'])} to {percent(w['positive_confirmation'])} for {p['bank']}" for p,w in pairs]
    movements = ', '.join(changes[:-1]) + ', and ' + changes[-1]
    all_zero_error = all(r['any_false_definite_datasets']==0 for r in err)
    errors_text = ("Neither procedure returned an incorrect definite answer in any dataset." if all_zero_error else
                   "The dataset-level error counts for the widened procedure were " +
                   ', '.join(f"{r['bank']} {r['wrong_definite_datasets']}/{n}" for r in primary) + ".")
    if len({(r['joint_failures'],r['mc_upper'],r['mc_lower']) for r in primary}) == 1 and all_pass:
        coverage_text = (f"Each bank had {primary[0]['joint_failures']:,}/{n:,} joint coverage failures. "
                         f"Each adjusted exact Clopper–Pearson interval had an upper endpoint of {percent(primary[0]['mc_upper'],4)}, "
                         "below the prespecified 0.25% failure threshold. These intervals have at least 95% simultaneous Monte Carlo confidence across the three banks.")
    else:
        coverage_text = ("Joint failure counts and adjusted exact upper bounds (at least 95% simultaneous Monte Carlo confidence) were " +
            ', '.join(f"{r['bank']} {r['joint_failures']}/{n} and {percent(r['mc_upper'],4)} ({r['coverage_conclusion']})" for r in primary) + ".")
    neg = min((p['negative_confirmation'] for _,p in pairs if p['negative_confirmation'] is not None),default=None)
    ending = ("Mean NO confirmation among infeasible targets exceeded 99% in each bank." if neg is not None and neg > .99
              else "The power table reports NO confirmation separately for each infeasible-target group.")
    groups = {(b['contrast_count'],b['target_count']) for b in banks.values()}
    dimensions = (f"all {next(iter(groups))[0]:,} contrasts and {next(iter(groups))[1]:,} target queries per menu" if len(groups)==1 else
                  "all registered contrasts and target subsets in each menu")
    discussion = (f"To address the single-distribution limitation, we tested the frozen 1.5× interval procedure without retuning on "
        f"three additional empirical banks from the registered Mage, Paladin, and Warrior validation-01 menus. "
        f"For each bank, we drew {n:,} datasets of {design['n']:,} complete paired seed rows. Exact bank means supplied ground truth for {dimensions}. "
        f"{coverage_text} {errors_text} Widening reduced average YES confirmation among feasible targets {movements}. "
        f"Lost confirmations became UNKNOWN. {ending}")
    put_text(out/'DISCUSSION_UPDATE.md', discussion)
    design_table = md_table(['Stage','Evidence'],[
        ['Input identity', 'All three requested validation-01 base menus matched original registration, confirmation, trace and coefficient hashes.'],
        ['Selection', 'All three use the common independently collected Round 1 fresh-v1 source stage.'],
        ['Pilot', f"{design['pilot_R']} full-path datasets per bank in a separate namespace. No pilot enters the tables."],
        ['Fixed design', f"SHA-256 {identity}. Timing selected R={n:,} before formal draws."],
        ['Intervals', 'Per-menu alpha 0.0025, all declared contrasts including diagonals, t with 16,383 degrees of freedom; original numerical guard and zero-variance semantics.'],
        ['Truth', 'Uniform over the complete stored rows. Exact rational empirical means and exact publication/target truth.'],
        ['Contract', '1% retention and gain offsets relative to the estimated reference, 10% cap headroom, half of task weight for retention and gain. All allowed helpers retain their obligations.']])
    put_text(out/'FINAL_REPORT.md',f"""# AISTATS 286 · Multidistribution calibration

Execution **COMPLETE**. Audit **PASS**. Coverage **{overall}**.

## Frozen 1.5× procedure

{ct}

Each dataset contributes one event across its full contrast family. The 98⅓% two-sided Clopper–Pearson intervals use tail probability 0.05/6 and jointly cover the three bank-specific failure probabilities with at least 95% Monte Carlo confidence. The prespecified decision compares each upper or lower endpoint with 0.25%.

## Original 1.0× procedure

{comp}

Within each dataset, both procedures use the same resampled rows, means and covariances. The 1.5× factor widens both original attained radii around each contrast estimate before publication and target decisions.

## Confirmation and abstention at the 1% contract

{pt}

Each target has equal weight within its exact-truth group. The feasible and infeasible columns have separate denominators. Target-level distributions use all feasible targets, including targets with zero observed confirmations. Empty truth groups are recorded as N/A. Full per-target numerators and rates are in target_power.csv.

## Dataset-level decision errors

{et}

Each count is the number of datasets with one or more errors of that kind across the entire menu. UNKNOWN is an abstention.

## Catalogue provenance

{effective}

{design_table}

## Interpretation

{discussion}

Inference concerns resampling from these specified finite empirical banks under their fixed policies. Historical Druid data are outside this three-bank confidence family. The power and decision-error tables describe observed frequencies. Input locations and digests are in bank_manifest.json. Replay commands are in REPRODUCE.md.
""")
    replay_table = md_table(['Bank','Formal IDs','Target labels checked','Fixed replay IDs','Conservative misses','Additional rare IDs','Audit'],
        [[r['menu'],r['unique_formal_ids'],r['target_labels_audited'],', '.join(map(str,r['fixed_replays'])),
          len(r['conservative_failure_ids']),', '.join(map(str,r['rare_replays'])) or 'none',r['audit_status']] for r in audits])
    put_text(out/'audit_report.md',f"""# Independent audit

**PASS** for all three complete cohorts under freeze {identity}.

{replay_table}

1. Rehashed all frozen sources, {len(design['inputs_sha256'])} archived input files, trace containers, contrast coefficients, target orders, and the preregistration. The inputs were independently matched to the digested Round 1 ZIP.
2. Verified exactly {n:,} consecutive formal IDs per bank. All {len(seen):,} formal sample-index digests were distinct across banks, and none occurred among the {len(pilot)} pilot datasets.
3. Each method pair shares one index vector, mean and covariance record. Exact recomputation on every replay checked those three digests.
4. Both directions of interval nesting were tested over all contrasts on every draw. Recomputed primary contrast-level and dataset-level misses were subsets of the original misses.
5. Recomputed every target transition from the stored labels. The widened definite YES and NO sets were each contained in the corresponding original set.
6. Recomputed false YES and NO events against independently verified exact truth. Every replicate with joint coverage had correct definite verdicts.
7. Rebuilt all class-conditional rates, UNKNOWN counts and per-target frequencies. Recomputed exact MC endpoints and checked them with a separate binomial inversion. A further pass across the delivered shards reproduced the bank tables.
8. Replayed the prespecified IDs plus up to the first 20 primary misses per bank. Replayed sampling, moment digests, contrast misses and complete label vectors matched. A separate direct numeric publication enumerator agreed on every target at both widths for every replay.

The per-bank audit.json files contain failure IDs, nested-set transition counts, replay IDs and numerical nesting checks. Each replicate_metrics.csv.gz stores separately interpretable false YES, false NO and any-error indicators. The audit evaluates execution and computations independently of whether a coverage criterion was met.
""")
    print(overall,flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('report','audit','out'):
        parser.add_argument('--'+name, type=Path, required=True)
    args = parser.parse_args()
    collect(args.report,args.audit,args.out)

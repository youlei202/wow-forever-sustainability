"""Set the common replication count using timing-only pilot receipts."""

import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess

from r3_common import (ALPHA, BANKS, CHUNK, COUNTS, ETA, FAMILY_BANKS, FORMAL, METHODS, N,
                       PILOT, PILOT_R, RARE_REPLAYS, ROOT, RULE, TAIL, read, require,
                       save_json, sha, verify_files)

UPSTREAM = ['scripts/env.sh', 'requirements-reproduce.lock', 'src/wowfs/__init__.py', 'src/wowfs/paths.py',
            'scripts/supplement_round1/stats.py', 'scripts/supplement_round1/confidence_solver.py',
            'scripts/supplement_round1/stage0.py', 'scripts/supplement_round2/r2_stats.py',
            'scripts/supplement_round2/r2_decision.py', 'scripts/supplement_round2/r2_decision_kernel.c',
            'src/wowfs/experiments/co_exact.py', 'src/wowfs/experiments/co_review_check.py',
            'src/wowfs/experiments/co_review_oracle.py', 'src/wowfs/experiments/co_native_analysis.py']
NEW = [f'scripts/supplement_round3/{name}.py' for name in
       ('r3_common', 'r3_inputs', 'r3_run', 'r3_freeze', 'r3_audit')]


def freeze(report, inputs, start_utc):
    require(not (report / 'preregistration.json').exists()
            and not any((report / 'records').rglob('*.npz')), 'This run already has a design or formal records')
    manifest = read(report / 'bank_manifest.json')
    verify_files(inputs, manifest['source_files'])
    frozen = ['bank_manifest.json', 'environment.json']
    per_rep_seconds = {}
    for label, bank_id in BANKS.items():
        file = f'pilot/{label}/execution.json'
        receipt = read(report / file)
        require(receipt['phase'] == 'pilot' and receipt['R'] == PILOT_R and receipt['menu'] == bank_id
                and receipt['namespace'] == PILOT and receipt['completed_shards'] == 1, 'Incomplete timing pilot')
        # Selection uses only timing and capacity. The pilot outcome arrays are not opened here.
        per_rep_seconds[label] = receipt['sampling_through_disk_seconds'] / PILOT_R
        frozen.extend([file, f'truth/{label}.json', f'truth/{label}_targets.csv'])
    now = datetime.now(timezone.utc)
    remaining = (start_utc + timedelta(hours=24) - now).total_seconds()
    reserved = 4 * 3600
    predicted = {r: 1800 + 2 * r * sum(per_rep_seconds.values()) for r in (10000, 5000)}
    possible = [r for r in (10000, 5000) if predicted[r] + reserved <= remaining]
    require(possible, 'BLOCKED: insufficient time for 5,000 per bank plus audit reserve')
    reps = possible[0]
    rules = dict(
        phase='Round 3 named empirical-distribution validation', created_utc=now.isoformat(),
        git_commit=subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
        request_sha256=sha(report / 'internal/request.txt'),
        banks={label: dict(menu=b['menu'], source_block=b['source_seed_block'], data=b['traces_sha256'],
                           family=b['contrast_sha256'], contrasts=b['contrast_count'], targets=b['target_count'])
               for label,b in manifest['banks'].items()},
        scientific_sources={n: sha(ROOT / n) for n in UPSTREAM + NEW},
        frozen_artifacts={name: sha(report / name) for name in frozen},
        inputs_sha256=manifest['source_files'], prior_freeze_sha256=manifest['round2_freeze_sha256'],
        n=N, R=reps, width_factors=list(METHODS), alpha_stat=ALPHA,
        primary_factor=1.5, descriptive_factor=1.0, rule=RULE,
        sample='Uniform IID bootstrap with replacement of complete seed rows. One shared index vector across all tasks and configurations.',
        moments='Sample means including registered reference, per-task sample covariance ddof=1, frozen paired Student-t Bonferroni; df=n-1.',
        endpoints='Round 2 legacy_intervals then widen signed attained radii by 1.5 before max/min propagation; equality included. Same moments in both arms.',
        zero_variance='Frozen Bonferroni rule preserves algebraic identities and sends nonstructural zero variance to infinite endpoints. Nonfinite endpoint or failed decision computation is flagged incomplete under the Round 2 execution rule.',
        truth='Uniform finite bank, exact rational mean over stored binary64 atoms. Contrast truth applies each frozen binary64 row using rational arithmetic; round once to binary64 for interval comparison. Decision truth uses exact decimal contract and exhaustive publication enumeration, projected to every target subset.',
        primary_bank_count=FAMILY_BANKS, eta_MC=ETA, mc_tail_per_bank=TAIL,
        primary_interval='K joint failures among R datasets; Clopper-Pearson. L=0 at K=0, otherwise beta.ppf(q,K,R-K+1); U=1 at K=R, otherwise beta.ppf(1-q,K+1,R-K), q=0.05/6.',
        primary_conclusion='SUPPORTED if U<=0.0025, UNDERCOVERAGE if L>0.0025, otherwise INCONCLUSIVE. Only three complete SUPPORTED banks imply ALL_THREE_SUPPORTED. Incomplete banks are NOT_EVALUATED.',
        descriptive_interval='Two-sided pointwise exact 95%, descriptive only.',
        primary_unit='One independent dataset per bank; no pooling across banks, contrasts, target masks, or two paired procedures.',
        decision_unit='Any false YES/NO/definite event per dataset. Report counts for both methods; no secondary simultaneous confidence claim.',
        power='Equally weight all targets in each exact-truth group; absent group gives N/A. Report group UNKNOWN and target-level min/median/max confirmations.',
        formal_namespace=FORMAL, pilot_namespace=PILOT, pilot_R=PILOT_R,
        rng='SHA256(UTF8(namespace + U+0000 + canonical_menu_id)); interpret as eight little-endian uint32 words, append replicate_id; SeedSequence then Generator(PCG64). integers(0,bank_row_count,n,dtype=int64).',
        replicate_ids=[0, reps-1], shard_size=CHUNK, record_counts=list(COUNTS),
        label_encoding='int8 [-1 NO,0 UNKNOWN,+1 YES]; axis order replicate, method [1,1.5], ascending target mask; optional item bit order is in each truth file.',
        miss_encoding='uint8 little-bit order over task-major, within-task cap/gain/retention rows, padding ignored.',
        replay_ids=[0,reps//4,reps//2,3*reps//4,reps-1], primary_failure_replay='Also replay the first at most 20 primary-failure IDs per bank, in increasing order.',
        primary_failure_replay_cap=RARE_REPLAYS, replay_checks='Regenerate sample and moment hashes, every contrast miss and target label; compare against an independent direct endpoint/publication evaluator.',
        time_budget=dict(start_utc=start_utc.isoformat(), horizon_hours=24, audit_reserve_hours=4,
                         measured_full_path_seconds_per_dataset=per_rep_seconds,
                         selection_projection='Serial sum for all banks x 2 plus 1800 s execution allowance. Compare frozen candidate R then retain 4 h for audit and delivery.',
                         execution_projection_seconds=predicted, remaining_seconds_at_freeze=remaining),
        stop_rule='No data-dependent extension, early stopping or bank selection. Resume identical IDs only after checking hashes. Failed computations and partial cohorts stay recorded.',
        amendment_rule='Keep this file immutable. Record any engineering correction with before/after hashes, impacts and recomputed IDs. Use original streams, R, banks and statistical protocol.')
    save_json(report / 'preregistration.json', rules)
    identity = sha(report / 'preregistration.json')
    with (report / 'preregistration.sha256').open('x') as out:
        out.write(identity + '  preregistration.json\n')
    for name in ['preregistration.json', 'preregistration.sha256', *frozen]:
        (report / name).chmod(0o444)
    print(f'Frozen R={reps} per bank; SHA256={identity}', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--inputs', type=Path, required=True)
    parser.add_argument('--start-utc', type=datetime.fromisoformat, required=True)
    args = parser.parse_args()
    freeze(args.report, args.inputs, args.start_utc)

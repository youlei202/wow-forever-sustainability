"""Verify the independently collected source blocks and build finite-population truth."""

import argparse
from fractions import Fraction
import hashlib
import json
from pathlib import Path

import numpy as np

from r3_common import (ALPHA, BANKS, N, REGISTRY, ROOT, R1_REPORT, RULE, MenuDomain,
                       array_sha, family_hash, prepare_family, read, require, save_csv,
                       save_json, sha)
from wowfs.experiments.co_exact import Model, Configuration, exhaustive
from wowfs.experiments.co_native_analysis import _domain
from wowfs.paths import canonical_hash


def build_manifest(inputs, round2_freeze):
    used = {}

    def file(relative):
        used[str(relative)] = sha(inputs / relative)
        return inputs / relative

    registry = file(REGISTRY)
    worlds = {r['world_id']: r for r in map(json.loads, registry.read_text().splitlines())}
    old = read(file(REGISTRY.parent / 'ANALYSIS_MANIFEST.json'))
    protocol = read(file(R1_REPORT / 'protocol_manifest.json'))
    confirmation = read(file(R1_REPORT / 'native_confirmation_manifest.json'))
    plan = file(R1_REPORT / 'evidence/native_execution/plan.json')
    receipts = file(R1_REPORT / 'evidence/native_execution/fresh_receipts.json')
    require(sha(registry) == old['registry_sha256'] and old['rule'] == protocol['rule'] == RULE,
            'Source registry or retention contract changed')
    require(confirmation['execution_status'] == 'COMPLETE' and not confirmation['duplicate_or_overlap']
            and confirmation['pilot_excluded_from_confirmation'] and confirmation['cells_failed'] == 0
            and confirmation['n_per_cell'] == N and confirmation['native_plan_sha256'] == sha(plan)
            and confirmation['acquisition_receipt_sha256'] == sha(receipts), 'Incomplete Round 1 provenance')
    seed_plan = read(plan)['closed_open_seed_mapping']
    require(seed_plan == confirmation['recorded_seed_mapping'], 'Seed-block map changed')
    inherited = read(round2_freeze)
    reused = [name for name in ('scripts/supplement_round1/stats.py', 'scripts/supplement_round2/r2_stats.py',
              'scripts/supplement_round2/r2_decision.py', 'scripts/supplement_round2/r2_decision_kernel.c',
              'src/wowfs/experiments/co_exact.py', 'src/wowfs/experiments/co_native_analysis.py')]
    for name in reused:
        require(sha(ROOT / name) == inherited['source_files'][name], 'Round 2 source changed: ' + name)

    banks = {}
    for label, menu in BANKS.items():
        world = worlds[menu]
        registered = next(r for r in protocol['catalogues'] if r['catalogue_id'] == menu)
        require(menu in old['world_ids'] and world['split'] == 'validation' and world['context']['class'] == label
                and canonical_hash({k: v for k, v in world.items() if k != 'world_sha256'}) ==
                world['world_sha256'] == registered['contract_sha256'], 'Class/registration mismatch')
        native_dir = Path('native_data/moments') / menu
        trace_rel = native_dir / 'TRACES.npz'
        traces = file(trace_rel)
        export = read(file(native_dir / 'export.json'))
        require(export == next(r for r in confirmation['menu_exports'] if r['catalogue_id'] == menu)
                and export['world_sha256'] == world['world_sha256'] and export['acquisition_sha256'] == sha(receipts)
                and export['output_hashes']['TRACES.npz'] == sha(traces), 'Paired array identity mismatch')
        moments_path = file(native_dir / 'MOMENTS_READABLE.json')
        require(sha(moments_path) == export['output_hashes']['MOMENTS_READABLE.json'], 'Moment receipt changed')
        moments = read(moments_path)
        native_bounds = R1_REPORT / 'evidence/native_fresh' / menu / 'bonferroni_t/BOUNDS_MANIFEST.json'
        bounds = read(file(native_bounds))
        layout = registered['layout']
        derived = _domain(world, 'base')
        require(json.loads(json.dumps(derived)) == layout == moments['domain']
                and sorted(registered['items']) == sorted(layout['left'] + layout['right'])
                and registered['history'] == world['history'], 'Registered base universe mismatch')
        with np.load(traces, allow_pickle=False) as archive:
            data, seeds = archive['dps'], archive['seed']
            require(data.dtype == np.float64 and data.shape == tuple(export['dimensions']) == (N, 2, 32)
                    and np.all(np.isfinite(data)), 'Incomplete paired data')
            require(archive['task_ids'].tolist() == layout['task_ids']
                    and archive['configuration_ids'].tolist() == layout['configuration_ids'], 'Axis labels changed')
        mapping = next(r for r in seed_plan if r['world_id'] == menu)
        start, stop = mapping['fresh']
        require(np.array_equal(seeds, np.arange(start, stop, dtype=np.int64))
                and export['seed_block_id'] == moments['seed_block_id'] == f'{start}:{len(seeds)}',
                'Seed block or order mismatch')
        refs = moments['reference_indices']
        require(refs == bounds['reference_indices'] and all(layout['configuration_ids'][r] ==
                registered['reference_configuration'] for r in refs), 'Estimated reference mismatch')
        family = prepare_family(moments, RULE)
        size = sum(len(t.rows) for t in family)
        family_id = family_hash(family)
        require(size == registered['fresh_family_size'] == bounds['family_size']
                and family_id == bounds['coefficient_sha256'] and bounds['alpha'] == ALPHA
                and bounds['N'] == N and bounds['df'] == N - 1 and bounds['rule'] == RULE,
                'Frozen simultaneous family does not match the menu')
        optional = sorted(set(registered['items']) - set(world['history']))
        require(registered['weights'] == world['task_weights'] and registered['policies'] == world['policies'],
                'Registered task or policy mismatch')
        banks[label] = dict(menu=menu, class_name=label, source_stage='Round 1 fresh-v1 independent confirmation',
                            selection='Requested validation-01 base menu; first-priority common complete stage.',
                            substitution=None, source_seed_block=export['seed_block_id'],
                            seed_ids=dict(start_inclusive=start, stop_exclusive=stop, step=1,
                                          dtype=str(seeds.dtype), sha256=array_sha(seeds)),
                            traces_path=str(trace_rel), traces_sha256=sha(traces), paired_data_sha256=array_sha(data),
                            seed_mapping=mapping, shape=list(data.shape), dtype=str(data.dtype),
                            axes=['seed','task','configuration'], layout=layout, history=world['history'],
                            optional_items=optional, policies=world['policies'], tasks=world['tasks'],
                            task_weights=world['task_weights'], rule=RULE, helper_permissions=registered['helpers'],
                            reference_indices=refs, world_sha256=world['world_sha256'], contrast_count=size,
                            contrast_sha256=family_id, target_count=1 << len(optional),
                            target_universe='Every subset of the registered non-history base items.',
                            task_bounds_manifest=str(native_bounds), moments_path=str(moments_path.relative_to(inputs)))
    return dict(banks=banks, selection_order=list(BANKS), source_files=used,
                original_round1_archive=dict(filename='AISTATS_286_round1_results_20261120T140218Z.zip',
                    sha256='efd2a0a565f47fa7b517cf25a06e5ef2338aba3af5cde0d5d83c7d87701cd5eb'),
                round2_freeze_sha256=sha(round2_freeze),
                inherited_source_hashes={name: inherited['source_files'][name] for name in reused})


def rational_mean(column):
    # All float64 denominators are powers of two. Accumulate in Python integers exactly.
    ratios = [float(v).as_integer_ratio() for v in column]
    denominator = max(d for _, d in ratios)
    return Fraction(sum(n * (denominator // d) for n, d in ratios), denominator * len(ratios))


def build_truth(report, inputs, bank):
    label = bank['class_name']
    domain = MenuDomain(bank)
    with np.load(inputs / bank['traces_path'], allow_pickle=False) as z:
        observations = z['dps']
    _, q, m = observations.shape
    means = [[rational_mean(observations[:, t, c]) for c in range(m)] for t in range(q)]
    rounded = np.asarray(means, dtype=np.float64)
    np.testing.assert_allclose(rounded, read(inputs / bank['moments_path'])['means'], rtol=1e-13, atol=2e-12)
    refs = [row[idx] for row, idx in zip(means, bank['reference_indices'], strict=True)]
    gains = tuple(r * Fraction(RULE['gain']) for r in refs)
    tolerances = tuple(r * Fraction(RULE['tolerance']) for r in refs)
    caps = tuple(r * (1 + Fraction(RULE['headroom'])) for r in refs)
    layout = bank['layout']
    model = Model({**dict.fromkeys(layout['left'], 0), **dict.fromkeys(layout['right'], 1)},
                  tuple(Configuration(s, tuple(row[c] for row in means)) for c, s in enumerate(domain.supports)),
                  tuple(map(str, bank['task_weights'])), tolerances, RULE['retention_mass'], domain.history,
                  caps, gains, RULE['gain_mass'])
    exact = exhaustive(model, all_solutions=True)
    require(exact['status'] in ('YES','NO'), 'Known-mean initial history failed')
    valid = sorted(domain.target_mask(p) for p in exact['solutions'])
    truth = [any((target & p) == target for p in valid) for target in range(domain.target_count)]
    # Independently check the optimized kernel against the rational, direct full-publication oracle.
    signs = {}
    for kind in ('cap','gain','retention'):
        values = ([[cap - x for x in row] for row, cap in zip(means, caps, strict=True)] if kind == 'cap'
                  else [[[x-y+shift for y in row] for x in row] for row, shift in
                        zip(means, ([-g for g in gains] if kind == 'gain' else tolerances), strict=True)])
        signed = np.where(np.asarray(values, dtype=object) >= 0, 1., -1.)
        for side in ('lower','upper'):
            signs[f'{kind}_{side}'] = signed
    lo, hi = domain.publication_families(signs)
    require(np.array_equal(lo, hi) and np.array_equal(np.flatnonzero(lo), valid)
            and np.array_equal(domain.project(lo), truth), 'Direct rational oracle and fast kernel differ')
    order = [dict(target_mask=int(t), items='|'.join(sorted(domain.names(t))), feasible=int(v))
             for t, v in enumerate(truth)]
    order_file = report / f'truth/{label}_targets.csv'
    save_csv(order_file, order)
    family = prepare_family({'means': rounded, 'reference_indices': bank['reference_indices']}, RULE)
    # Round 2 compares exact empirical means applied to the declared binary64 coefficient rows.
    contrast_truth = np.asarray([[float(sum(Fraction(float(coeff[i])) * row[i] for i in np.flatnonzero(coeff)))
                         for coeff in t.rows] for t, row in zip(family, means, strict=True)])
    truth_file = report / f'truth/{label}.json'
    save_json(truth_file, dict(menu=bank['menu'], traces_sha256=bank['traces_sha256'],
              exact_mean=[[str(v) for v in row] for row in means], contrast_truth=contrast_truth.tolist(),
              contrast_truth_sha256=array_sha(contrast_truth), model_sha256=model.digest,
              target_truth=truth, valid_publication_masks=valid, optional_items=list(domain.optional_items),
              mask_order='Ascending integer mask; least significant bit is the first lexicographic optional item.',
              target_order_sha256=sha(order_file), exact_oracle_and_kernel_agree=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('report', 'inputs', 'round2-freeze'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    manifest = build_manifest(args.inputs, args.round2_freeze)
    save_json(args.report / 'bank_manifest.json', manifest)
    for bank in manifest['banks'].values():
        build_truth(args.report, args.inputs, bank)
        print(bank['menu'], 'inputs and exact truth verified', flush=True)


if __name__ == '__main__':
    main()

"""Check the sealed native input and reconstruct historical query certificates."""

import argparse
from collections import Counter
import csv
from fractions import Fraction
from itertools import product
import hashlib
import json
from pathlib import Path
import sys

import numpy as np

from wowfs.experiments.co_native_analysis import certify_queries, finite_bounds
from wowfs.experiments.co_review_check import (
    compare_certificates, digest, inside, load_moments, read,
)
from wowfs.paths import atomic_json, canonical_hash


DRUID = 'co_druid_passive_resources__validation_02'
TRIPLE = ('a04', 'x1', 'x3')
REGISTRY = 'CATALOG_REGISTRY.jsonl'


def load_original(bundle):
    native = bundle / 'data/native'
    register = native / REGISTRY
    analysis = read(native / 'ANALYSIS_MANIFEST.json')
    if digest(register) != analysis['registry_sha256']:
        raise ValueError('Registered catalogue hash differs from analysis')
    worlds = {world['world_id']: world for world in map(json.loads, register.read_text().splitlines())}
    worlds = [worlds[key] for key in analysis['world_ids']]
    for world in worlds:
        if canonical_hash({k: v for k, v in world.items() if k != 'world_sha256'}) != world['world_sha256']:
            raise ValueError(f"Changed catalogue definition: {world['world_id']}")
    return native, analysis, worlds


def write_csv(path, rows, fields=None):
    rows = list(rows)
    fields = fields or list(dict.fromkeys(key for row in rows for key in row))
    with path.open('w', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def verify_consumed_evidence(bundle, worlds):
    """Verify precisely the sealed assets consumed by this reconstruction."""
    seal = bundle / 'REVIEW_MANIFEST.json'
    entries = read(seal)['files']
    if isinstance(entries, dict):
        entries = [dict(path=name, **({'sha256': value} if isinstance(value, str) else value)) for name, value in entries.items()]
    by_name = {entry['path']: entry for entry in entries}
    if len(by_name) != len(entries):
        raise ValueError('Duplicate sealed manifest path')
    consumed = [f'data/native/{name}' for name in (REGISTRY, 'ANALYSIS_MANIFEST.json', 'NATIVE_DECISIONS.json')]
    for world in worlds:
        base = f"data/native/{world['world_id']}"
        consumed.extend(f'{base}/{name}' for name in ('MOMENTS.npz', 'MOMENTS_READABLE.json', 'BOUNDS.npz'))
        for variant in world['universe_variants']:
            consumed.append(f'{base}/{variant}/CONFIDENCE_CERTIFICATES.json')
        consumed.append(f'{base}/base/EXACT_QUERIES.json')
    for name in consumed:
        path = inside(bundle, name)
        row = by_name[name]
        if digest(path) != row['sha256'] or ('bytes' in row and path.stat().st_size != row['bytes']):
            raise ValueError(f'Sealed file changed: {name}')
    return dict(status='PASS', manifest_sha256=digest(seal), checked_files=len(consumed),
                scope='Every file consumed by this check. Unrelated archived code is outside the check.',
                files={name: by_name[name]['sha256'] for name in consumed})


def directions(world, moments, rule, manifest):
    means = moments['means']
    q_count, m_count = means.shape
    row_ids = moments['domain']['configuration_ids']
    coefficient_hash = hashlib.sha256()
    offsets = {'cap': 1 + float(Fraction(rule['headroom'])),
               'gain': -float(Fraction(rule['gain'])),
               'retention': float(Fraction(rule['tolerance']))}
    nrows = 0
    for q, task in enumerate(world['tasks']):
        ref = moments['reference_indices'][q]
        for group, offset in offsets.items():
            indexes = [(c, None) for c in range(m_count)] if group == 'cap' else product(range(m_count), repeat=2)
            coefficients = []
            for c, d in indexes:
                vector = np.zeros(m_count, dtype=np.float64)
                vector[ref] += offset
                vector[c] += -1 if d is None else 1
                if d is not None:
                    vector[d] -= 1
                coefficients.append(vector)
                nrows += 1
                yield dict(catalogue_id=world['world_id'], task_id=task['task_id'], contrast=group,
                           config_c=row_ids[c], config_d='' if d is None else row_ids[d], reference=row_ids[ref],
                           coefficients=json.dumps({row_ids[i]: vector[i] for i in np.flatnonzero(vector)}, separators=(',', ':')))
            coefficient_hash.update(np.asarray(coefficients).tobytes())
    if nrows != q_count * (m_count + 2 * m_count**2) or nrows != manifest['family_size']:
        raise ValueError('Contrast family size differs')
    if coefficient_hash.hexdigest() != manifest['coefficient_sha256']:
        raise ValueError('Contrast coefficient identity differs')


def run(bundle, output):
    evidence, tables = output / 'evidence', output / 'tables'
    if (evidence / 'stage0_reconstruction.json').exists():
        raise FileExistsError('Completed Stage 0 evidence already exists')
    native, analysis, worlds = load_original(bundle)
    seal = verify_consumed_evidence(bundle, worlds)
    original = {(r['world_id'], r['query_id']): r for r in read(native / 'NATIVE_DECISIONS.json') if r['variant'] == 'base'}
    alpha, rule = analysis['alpha_per_unit'], analysis['rule']
    query_rows, inventory, direction_rows = [], [], []
    druid_queries = None
    for world in worlds:
        world_id = world['world_id']
        source = native / world_id
        moments = load_moments(source, world)
        bounds = finite_bounds(moments, rule, alpha)
        with np.load(source / 'BOUNDS.npz', allow_pickle=False) as saved_bounds:
            errors = {key: float(np.max(np.abs(saved_bounds[key] - bounds[key]))) for key in saved_bounds.files}
            signs = {key: bool(np.array_equal(saved_bounds[key] >= 0, bounds[key] >= 0)) for key in saved_bounds.files}
        if max(errors.values()) > 1e-10 or not all(signs.values()):
            raise ValueError(f'Changed saved bounds or signs: {world_id}, {errors}, {signs}')
        direction_rows.extend(directions(world, moments, rule, bounds['manifest']))
        for variant in world['universe_variants']:
            cert = certify_queries(world, moments, bounds, rule, variant)
            original_cert = read(source / variant / 'CONFIDENCE_CERTIFICATES.json')
            compare_certificates(original_cert, cert)
            if variant != 'base':
                continue
            exact = read(source / variant / 'EXACT_QUERIES.json')['queries']
            for row, exact_row in zip(cert['queries'], exact, strict=True):
                key = (world_id, row['query_id'])
                old = original.pop(key)
                if (row['query_id'], row['required'], row['status'], exact_row['mean_answer']['status']) != (
                    exact_row['query_id'], old['required'], old['confidence_status'], old['fresh_mean_answer']
                ):
                    raise ValueError(f'Archive and recomputed identity differ: {key}')
                query_rows.append(dict(base_query_id='/'.join(key), catalogue_id=world_id,
                                       query_id=key[1], target_ids=json.dumps(row['required']),
                                       original_statistical_answer=row['status'], original_mean_table_answer=old['fresh_mean_answer'],
                                       earlier_development_prediction=old['development_prediction'],
                                       original_development_selected_publication=json.dumps(old['frozen_prediction_witness']),
                                       original_development_witness_check=json.dumps(old['prediction_witness_confidence_check']),
                                       original_confirmation_witness=json.dumps(row['witness']),
                                       original_optimistic_publication=json.dumps(row['optimistic_completion']),
                                       family_id=bounds['manifest']['coefficient_sha256'],
                                       sample_size=moments['N'], alpha_menu=alpha,
                                       original_seed_block_id=moments['seed_block_id'],
                                       historical_source=str(source / variant / 'CONFIDENCE_CERTIFICATES.json')))
        inventory.append(dict(catalogue_id=world_id, event=bounds['manifest'], world_sha256=world['world_sha256'],
                              variants=world['universe_variants'], covariance_archive_sha256=digest(source / 'MOMENTS.npz'),
                              covariance_archive=str(source / 'MOMENTS.npz'), seed_block_id=moments['seed_block_id'],
                              base_cells=len(world['base_candidate_indices']) * len(world['base_partner_indices']) * len(world['tasks']),
                              endpoint_max_absolute_errors=errors, endpoint_signs_identical=signs))
        print(f'{world_id}: compared bounds and {len(world["universe_variants"])} publication certificates', flush=True)
        if world_id == DRUID:
            targets = [('a04', 'x1'), ('a04', 'x3'), ('x1', 'x3'), TRIPLE]
            druid_world = {**world, 'queries': [dict(query_id=label, required=list(target))
                                               for label, target in zip(('AB', 'AC', 'BC', 'ABC'), targets, strict=True)]}
            druid_queries = certify_queries(druid_world, moments, bounds, rule, 'base')
            atomic_json(evidence / 'stage0_druid_exhaustive.json', druid_queries)
    if original or len(query_rows) != 128 or len({r['base_query_id'] for r in query_rows}) != 128:
        raise ValueError('Base cohort is incomplete or nonunique')
    if druid_queries is None or druid_queries['examined_publications'] != 1024:
        raise ValueError('Druid publication universe differs')
    triple = druid_queries['queries'][-1]
    if sum(triple['exhaustive_target_publication_counts']['possible'].values()) != 128:
        raise ValueError('Druid triple publication cohort differs')
    write_csv(tables / 'original_registered_queries.csv', query_rows)
    family_file = evidence / 'original_contrast_family.csv'
    write_csv(family_file, direction_rows)
    result = dict(status='PASS', bundle_check=seal, analysis_manifest_sha256=digest(native / 'ANALYSIS_MANIFEST.json'),
                  historical_event_scope='Full measured menu per catalogue, including nested expansion if observed',
                  catalogues=inventory, validated_variants=sum(len(r['variants']) for r in inventory),
                  registered_counts=dict(Counter(r['original_statistical_answer'] for r in query_rows)),
                  druid_pair_triple_counts={row['query_id']: row['status'] for row in druid_queries['queries']},
                  druid_abc_publications=128, druid_history_publications=1024,
                  contrast_member_file='evidence/original_contrast_family.csv', contrast_member_file_sha256=digest(family_file),
                  base_physical_cells=sum(row['base_cells'] for row in inventory),
                  new_cell_seed_evaluations=0, additional_error_budget=0)
    atomic_json(evidence / 'stage0_reconstruction.json', result)
    print(json.dumps({k: v for k, v in result.items() if k != 'catalogues'}, indent=2), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    options = parser.parse_args()
    print(' '.join(sys.argv), flush=True)
    run(options.bundle, options.output)

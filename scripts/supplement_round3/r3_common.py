"""Shared definitions for fixed-sample calibration on the three registered banks."""

import csv
import hashlib
import json
import os
from pathlib import Path
import sys

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts/supplement_round2'))
from r2_stats import ALPHA, KAPPA, N, RULE, family_hash, legacy_intervals, prepare_family, widen
from r2_decision import DecisionDomain, _kernel, _row_mask

BANKS = {
    'Mage': 'co_mage_timed_resources__validation_01',
    'Paladin': 'co_paladin_seal_twisting__validation_01',
    'Warrior': 'co_warrior_weapon_skill__validation_01',
}
PILOT = 'AISTATS286/round3/multidistribution/v1/pilot'
FORMAL = 'AISTATS286/round3/multidistribution/v1/formal'
PILOT_R = 12
CHUNK = 100
METHODS = (1.0, KAPPA)
ETA = .05
FAMILY_BANKS = 3
TAIL = ETA / (2 * FAMILY_BANKS)
RARE_REPLAYS = 20
R1_REPORT = Path('reports/rebuttal_round1')
REGISTRY = Path('verified_inputs/review-v2/data/native/CATALOG_REGISTRY.jsonl')
COUNTS = ('yes', 'no', 'unknown', 'false_yes', 'false_no', 'any_false_definite',
          'true_feasible_yes', 'true_infeasible_no', 'true_feasible_unknown', 'true_infeasible_unknown')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def array_sha(array):
    return hashlib.sha256(np.ascontiguousarray(array).tobytes()).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def save_json(path, value):
    with path.open('x') as stream:
        json.dump(value, stream, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
        stream.write('\n')


def save_csv(path, rows):
    with path.open('x', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def rng_for(namespace, bank_id, replicate_id):
    digest = hashlib.sha256((namespace + '\0' + bank_id).encode('utf-8')).digest()
    words = np.frombuffer(digest, dtype='<u4').tolist()
    return np.random.Generator(np.random.PCG64(np.random.SeedSequence([*words, replicate_id])))


class MenuDomain(DecisionDomain):
    """Supply the registered menu to the frozen two-task, 32-configuration kernel."""

    def __init__(self, bank):
        layout = bank['layout']
        self.items = tuple(layout['left'] + layout['right'])
        self.history = frozenset(bank['history'])
        self.optional_items = tuple(sorted(set(self.items) - self.history))
        self.optional_index = {item: bit for bit, item in enumerate(self.optional_items)}
        self.supports = tuple(map(frozenset, layout['supports']))
        self.configuration_ids = tuple(layout['configuration_ids'])
        self.target_count = 1 << len(self.optional_items)
        require(bank['task_weights'] == [.5, .5] and bank['rule'] == RULE
                and len(self.supports) == 32 and len(layout['task_ids']) == 2,
                'Menu is outside the verified kernel domain')
        require(self.target_count == bank['target_count'] and len(self.items) <= 64,
                'Target universe or publication mask width mismatch')
        item_bits = {item: 1 << bit for bit, item in enumerate(self.items)}
        self.source_bits = np.asarray([sum(item_bits[i] for i in s) for s in self.supports], dtype=np.uint64)
        self.publication_bits = np.asarray([sum(item_bits[i] for i in self.names(m) | self.history)
                                            for m in range(self.target_count)], dtype=np.uint64)
        active = (self.publication_bits[:, None] & self.source_bits) == self.source_bits
        self.active_bits = _row_mask(active)
        self.history_rows = np.flatnonzero(active[0])
        require(len(self.history_rows) > 0 and np.all(self.active_bits != 0), 'Empty publication history')
        self.kernel = _kernel()


def reshape(family, lo, hi):
    return {f'{kind}_{side}': np.stack([task[part].reshape(shape) for task in flat])
            for kind, (part, shape) in family[0].lower_shape.items()
            for side, flat in (('lower', lo), ('upper', hi))}


def target_counts(codes, truth):
    yes, no, unknown = codes == 1, codes == -1, codes == 0
    fy, fn = np.count_nonzero(yes & ~truth), np.count_nonzero(no & truth)
    return [yes.sum(), no.sum(), unknown.sum(), fy, fn, int(bool(fy or fn)),
            (yes & truth).sum(), (no & ~truth).sum(), (unknown & truth).sum(), (unknown & ~truth).sum()]


def verify_files(root, hashes):
    for name, identity in hashes.items():
        require(sha(root / name) == identity, f'Hash mismatch for {name}')


def verify_freeze(report, inputs):
    freeze_path = report / 'preregistration.json'
    identity = sha(freeze_path)
    require(identity == (report / 'preregistration.sha256').read_text().split()[0], 'Preregistration digest changed')
    design = read(freeze_path)
    require(design['R'] in (5000, 10000) and design['n'] == N and design['alpha_stat'] == ALPHA
            and design['width_factors'] == list(METHODS) and design['rule'] == RULE
            and design['formal_namespace'] == FORMAL and design['pilot_namespace'] == PILOT
            and design['mc_tail_per_bank'] == TAIL and design['primary_bank_count'] == len(BANKS),
            'Protocol constants differ from freeze')
    verify_files(ROOT, design['scientific_sources'])
    verify_files(report, design['frozen_artifacts'])
    manifest = read(report / 'bank_manifest.json')
    verify_files(inputs, manifest['source_files'])
    return design, identity


def save_npz(path, **arrays):
    """Publish a complete file exclusively, including on shared filesystems."""
    tmp = path.with_name(f'.{path.stem}.{os.getpid()}.tmp')
    try:
        with tmp.open('xb') as stream:
            np.savez_compressed(stream, **arrays)
        os.link(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)

# Reproduce the three-bank calibration

The archive root contains the frozen design, exact finite-bank truth, complete pilot and formal records, the audit, source snapshot and result tables. Use an empty output directory for each new replay. The delivered records remain available for comparison.

## Rebuild the tables from the archive

From the extracted archive root, use Python 3.12 and the packages in environment.json. The retained upstream modules import NumPy, SciPy, PyArrow and PyYAML. The direct-oracle audit additionally imports OR-Tools and its dependencies. The Linux execution used GCC 13.3 and single-threaded BLAS.

```bash
bundle=$(pwd)
export WOWFS_WORK_ROOT="$(dirname "$bundle")/round3-work"
mkdir -p "$WOWFS_WORK_ROOT"
source "$bundle/source/scripts/env.sh"
sha256sum --quiet -c SHA256SUMS
bash "$bundle/reproduce.sh" summary "$WOWFS_WORK_ROOT/verified-summary"
```

For a fresh Python installation, create the environment under the work root before running the summary command.

```bash
python3.12 -m venv "$WOWFS_WORK_ROOT/envs/round3"
export ROUND3_PYTHON="$WOWFS_WORK_ROOT/envs/round3/bin/python"
"$ROUND3_PYTHON" -m pip install numpy==2.5.3 scipy==1.18.1 pyarrow==21.0.0 \
    ortools==9.14.6206 pandas==3.0.6 PyYAML==6.0.3
```

Summary mode reads the archived target labels, contrast miss bitsets, exact truth and audit receipts. It can regenerate both numerical tables and prose using just the shared archive. Compare the output directly.

```bash
diff "$bundle/coverage_summary.csv" "$WOWFS_WORK_ROOT/verified-summary/summary/coverage_summary.csv"
diff "$bundle/target_power.csv" "$WOWFS_WORK_ROOT/verified-summary/summary/target_power.csv"
```

## Replay from the original paired rows

Use the previously delivered AISTATS_286_round1_results_20261120T140218Z.zip. Its SHA-256 is efd2a0a565f47fa7b517cf25a06e5ef2338aba3af5cde0d5d83c7d87701cd5eb. The source_files object in bank_manifest.json lists all 18 required members with paths relative to its root and individual digests. The three arrays have these suffixes.

```text
native_data/moments/co_mage_timed_resources__validation_01/TRACES.npz
native_data/moments/co_paladin_seal_twisting__validation_01/TRACES.npz
native_data/moments/co_warrior_weapon_skill__validation_01/TRACES.npz
```

Existing workspaces can point ROUND1_ROOT to the original run directory. To extract the necessary members from the original archive into an empty directory, set ROUND1_ZIP to the archive path and run the following commands.

```bash
export ROUND1_ROOT="$WOWFS_WORK_ROOT/inputs/round1"
mkdir -p "$ROUND1_ROOT"
"${ROUND3_PYTHON:-python}" - "$ROUND1_ZIP" "$ROUND1_ROOT" "$bundle/bank_manifest.json" <<'PY'
import hashlib, json, shutil, sys, zipfile
from pathlib import Path
original, dest, manifest_path = map(Path, sys.argv[1:])
manifest = json.loads(manifest_path.read_text())
with original.open('rb') as raw:
    assert hashlib.file_digest(raw, 'sha256').hexdigest() == manifest['original_round1_archive']['sha256']
with zipfile.ZipFile(original) as archive:
    for member, expected in manifest['source_files'].items():
        target = dest / member
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(member) as src, target.open('xb') as out:
            shutil.copyfileobj(src, out)
        with target.open('rb') as saved:
            assert hashlib.file_digest(saved, 'sha256').hexdigest() == expected
PY
bash "$bundle/reproduce.sh" audit "$WOWFS_WORK_ROOT/verified-audit"
ROUND3_WORKERS=16 bash "$bundle/reproduce.sh" full "$WOWFS_WORK_ROOT/full-replay"
```

Audit mode checks source and input digests, independently sums the original rows for exact means, recomputes every saved target outcome summary, and replays the five prespecified IDs plus eligible primary failures with a separate direct publication oracle. Full mode regenerates all original formal IDs under the delivered freeze and then runs the same audit. An interrupted full replay can resume in the same replay directory. Each existing shard is checked against the freeze, bank, namespace, ID schedule and target order.

## Record layout

The records directory contains a folder per class and one compressed NumPy shard for each set of 100 consecutive IDs. Each shard stores the bank, freeze digest, method order, target order digest and dataset IDs. The labels array has dimensions datasets × methods × targets. Its signed bytes use +1 for YES, −1 for NO and 0 for UNKNOWN. The methods array records the order 1.0, 1.5. Each truth CSV lists the ascending mask and item names for every target. The two arms share an index digest, mean digest and covariance digest per dataset.

The array missed_contrast_bits contains the full miss indicators packed little-bit-first, in registered task, contrast type and configuration order. The counts array follows the names stored in count_names. The independent audit also exports readable compressed per-dataset metrics. Power rates have one denominator for each exact truth group. All Monte Carlo coverage and error denominators count datasets.

The source directory contains the exact frozen modules and the reporting code. round3_changes.patch records the Round 3 additions against the recorded repository commit. The input archive member names, hashes, seed ranges, reference indices, dimensions and policy metadata are portable across machines.

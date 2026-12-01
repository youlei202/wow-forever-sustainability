"""Stage a portable source snapshot and build verified internal and anonymous archives."""

import argparse
import gzip
import hashlib
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import zipfile

import numpy as np

from r3_common import ROOT, read, require, save_json, sha, verify_files

EXTRA = ['r3_collect.py', 'r3_package.py', 'reproduce.sh', 'REPRODUCE.md']
FLAT = ['preregistration.json','preregistration.sha256','bank_manifest.json','environment.json',
        'coverage_summary.csv','decision_summary.csv','power_summary.csv','target_power.csv',
        'audit_report.md','FINAL_REPORT.md','DISCUSSION_UPDATE.md','STATUS.json','round3_changes.patch',
        'REPRODUCE.md','reproduce.sh']


def stage(report):
    design = read(report / 'preregistration.json')
    verify_files(ROOT, design['scientific_sources'])
    sources = set(design['scientific_sources']) | {f'scripts/supplement_round3/{key}' for key in EXTRA}
    for name in sorted(sources):
        destination = report / 'source' / name
        destination.parent.mkdir(exist_ok=True,parents=True)
        shutil.copyfile(ROOT / name, destination)
    for key in ('reproduce.sh','REPRODUCE.md'):
        shutil.copyfile(ROOT / 'scripts/supplement_round3' / key, report / key)
    (report / 'reproduce.sh').chmod(0o755)
    with (report / 'round3_changes.patch').open('xb') as patch:
        for name in sorted(n for n in sources if n.startswith('scripts/supplement_round3/')):
            result = subprocess.run(['git','diff','--no-index','--no-color','--','/dev/null',name],
                                    cwd=ROOT, capture_output=True)
            require(result.returncode == 1, 'Expected one new Round 3 source file in diff')
            patch.write(result.stdout)
    verify_files(report / 'source', design['scientific_sources'])


def write_sums(report, dest, files):
    with (report / dest).open('x') as out:
        for name in sorted(files):
            out.write(f'{sha(report / name)}  {name}\n')


def archive(report, path, files):
    with zipfile.ZipFile(path, 'x', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for name in sorted(files):
            z.write(report / name, name)
    with zipfile.ZipFile(path) as z:
        require(z.testzip() is None and len(z.namelist()) == len(set(files)) and set(z.namelist()) == set(files),
                'Archive entries or CRC mismatch')
        for name in files:
            with z.open(name) as src:
                require(hashlib.file_digest(src,'sha256').hexdigest() == sha(report / name), f'Archive mismatch {name}')


def anonymous_scan(path):
    # Also inspect nested strings inside compressed records, including samples and target metadata.
    private_prefixes = [str(Path.home()), str(ROOT.parent.parent)]
    markers = [p.encode().lower() for p in private_prefixes if len(p) > 4]
    account = Path.home().name.encode().lower()
    if len(account) > 3 and account not in (b'root', b'user'):
        markers.append(account)
    pattern = re.compile(rb'j-\d{6,}-job-\d+|ssh[.]cloud[.]sdu[.]dk|-----begin \w* ?private key-----|'
                         rb'(?:gh[pousr]_|sk-proj-)[a-zA-Z0-9_-]{18,}|/(?:home|Users)/[\w.-]+/', re.I)
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            contents = z.read(name)
            if name.endswith('.npz'):
                with np.load(io.BytesIO(contents),allow_pickle=False) as arrays:
                    texts = [name, *arrays.files]
                    for key in arrays.files:
                        if arrays[key].dtype.kind in ('U','S'):
                            texts.extend(map(str,arrays[key].ravel()))
                contents = '\n'.join(texts).encode()
            elif name.endswith('.gz'):
                contents = gzip.decompress(contents)
            text = name.encode() + b'\n' + contents
            require(not pattern.search(text) and not any(mark in text.lower() for mark in markers),
                    f'Anonymization check failed for {name}')


def pack(report):
    files = set(FLAT)
    for directory in ('source','truth','pilot','records','audit'):
        files.update(str(p.relative_to(report)) for p in (report/directory).rglob('*')
                     if p.is_file() and not p.name.startswith('.') and '__pycache__' not in p.parts)
    write_sums(report, 'SHA256SUMS', files)
    files.add('SHA256SUMS')
    delivery = report / 'delivery'
    delivery.mkdir(exist_ok=True)
    prefix = 'AISTATS_286_round3_multidistribution_' + report.name
    anon = delivery / (prefix + '_anonymous.zip')
    private = delivery / (prefix + '_internal.zip')
    archive(report, anon, files)
    anonymous_scan(anon)
    save_json(report/'internal/public_copy_receipt.json',dict(file=anon.name,sha256=sha(anon),
              entries=len(files),size_bytes=anon.stat().st_size,anonymity_check='PASS',
              retained='All scientific inputs by relative locator and digest, every output, frozen method and source snapshot.',
              private_metadata_location='Internal provenance directory.'))
    internal = {str(p.relative_to(report)) for p in (report/'internal').glob('*') if p.is_file()}
    # Historical report wording is kept locally; the internal archive contains the final reporting version.
    private_files = files | internal
    write_sums(report, 'INTERNAL_SHA256SUMS', private_files)
    archive(report, private, private_files | {'INTERNAL_SHA256SUMS'})
    with zipfile.ZipFile(anon) as a, zipfile.ZipFile(private) as b:
        for name in files:
            require(a.read(name) == b.read(name),'Different public and internal scientific evidence: '+name)
    write_sums(delivery, 'ZIP_SHA256SUMS', {anon.name,private.name})
    save_json(delivery/'delivery_receipt.json',dict(archive_status='VERIFIED',public_copy_sha256=sha(anon),
              internal_copy_sha256=sha(private),public_members=len(files),public_members_byte_identical_in_internal=True,
              anonymous_bytes=anon.stat().st_size,internal_bytes=private.stat().st_size,
              zip_crc_and_member_hashes='PASS',anonymous_scan='PASS',scientific_status=read(report/'STATUS.json')))
    print(anon, sha(anon),flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('stage', choices=['stage','pack'])
    parser.add_argument('--report',type=Path,required=True)
    args = parser.parse_args()
    (stage if args.stage=='stage' else pack)(args.report)

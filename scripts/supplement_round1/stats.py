"""Fixed-family Bonferroni-t and task-wise Gaussian multiplier statistics."""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
from fractions import Fraction
from functools import lru_cache
import hashlib
import math
import os
from pathlib import Path
import subprocess
import time

import numpy as np
from scipy.stats import t as student_t

from wowfs.paths import canonical_hash

PRIMARY = "bonferroni_t"
COMPARATOR = "gaussian_max_t"
FAMILIES = ("cap", "gain", "retention")


@dataclass(frozen=True)
class TaskContrasts:
    rows: np.ndarray
    representative_rows: np.ndarray
    representative_signs: np.ndarray
    sparse_indices: np.ndarray
    sparse_coefficients: np.ndarray
    lower_shape: dict


def _task_family(dim, ref, offsets):
    blocks = []
    lower_shape = {}
    for family, offset in zip(FAMILIES, offsets, strict=True):
        shape = (dim,) if family == "cap" else (dim, dim)
        start = sum(len(row) for row in blocks)
        rows = np.zeros((math.prod(shape), dim))
        for i, pair in enumerate(np.ndindex(shape)):
            rows[i, ref] += offset
            rows[i, pair[0]] += -1 if family == "cap" else 1
            if family != "cap":
                rows[i, pair[1]] -= 1
        blocks.append(rows)
        lower_shape[family] = (slice(start, start + len(rows)), shape)
    full_rows = np.vstack(blocks)

    # The absolute standardized max is invariant to nonzero rescaling and sign.
    # Keep all declared rows in the inference family and only remove exact
    # proportional copies (same floating-point normalized direction) in the max.
    scale_index = np.argmax(np.abs(full_rows), axis=1)
    scale = full_rows[np.arange(len(full_rows)), scale_index]
    normalized = np.zeros_like(full_rows)
    np.divide(full_rows, scale[:, None], out=normalized, where=scale[:, None] != 0)
    directions, representative = np.unique(normalized, axis=0, return_index=True)
    signs = np.sign(scale[representative])
    index = np.zeros((len(directions), 3), dtype=np.int32)
    coefficients = np.zeros((len(directions), 3))
    for j, row in enumerate(directions):
        nz = np.flatnonzero(row)
        if len(nz) > 3:
            raise ValueError("Declared contrast has more than three coordinates")
        index[j, :len(nz)] = nz
        coefficients[j, :len(nz)] = row[nz]
    return TaskContrasts(full_rows, representative, signs, index, coefficients, lower_shape)


@lru_cache(maxsize=32)
def _cached_family(dim, reference_indices, offsets):
    return tuple(_task_family(dim, ref, offsets) for ref in reference_indices)


def prepare_family(moments, rule):
    mean = np.asarray(moments["means"])
    q, dim = mean.shape
    refs = tuple(map(int, moments["reference_indices"]))
    if len(refs) != q or any(not 0 <= i < dim for i in refs):
        raise ValueError("Reference-to-configuration mapping differs from dimensions")
    offsets = (
        1 + float(Fraction(rule["headroom"])),
        -float(Fraction(rule["gain"])),
        float(Fraction(rule["tolerance"])),
    )
    return _cached_family(dim, refs, offsets)


def family_hash(family):
    digest = hashlib.sha256()
    for task in family:
        digest.update(task.rows.tobytes())
    return digest.hexdigest()


def covariance_factor(matrix):
    """Symmetric eigenfactor with deterministic column signs and PSD audit."""
    matrix = np.asarray(matrix, dtype=float)
    if matrix.ndim != 2 or matrix.shape[0] != matrix.shape[1] or not np.isfinite(matrix).all():
        raise ValueError("Invalid covariance matrix")
    scale = max(1., float(np.linalg.norm(matrix, ord=np.inf)))
    tolerance = 32 * len(matrix) * np.finfo(float).eps * scale
    asymmetry = float(np.max(np.abs(matrix - matrix.T)))
    if asymmetry > tolerance:
        raise ValueError(f"Covariance is not symmetric: {asymmetry} vs {tolerance}")
    eigen, vectors = np.linalg.eigh((matrix + matrix.T) / 2)
    if eigen[0] < -tolerance:
        raise ValueError(f"Covariance is not PSD: {eigen[0]} vs {-tolerance}")
    positive = eigen > 0
    vectors = vectors[:, positive]
    if vectors.shape[1]:
        pivots = np.argmax(np.abs(vectors), axis=0)
        vectors *= np.sign(vectors[pivots, np.arange(vectors.shape[1])])[None, :]
    factor = np.ascontiguousarray(vectors * np.sqrt(eigen[positive]))
    return factor, dict(
        rank=int(positive.sum()),
        negative_eigenvalues_clipped=int(np.count_nonzero(eigen < 0)),
        minimum_eigenvalue=float(eigen[0]), asymmetry=asymmetry,
        tolerance=tolerance, covariance_max_abs_correction=float(np.max(np.abs(factor @ factor.T - matrix))),
    )


def inner_config(alpha, tasks, multiplier=1):
    task_alpha = alpha / tasks
    draws = (1 << math.ceil(math.log2(max(32768, 32 / task_alpha)))) * multiplier
    # One-based order statistic. Fail if a modified protocol could not estimate it.
    order = math.ceil((draws + 1) * (1 - task_alpha))
    if not 1 <= order <= draws:
        raise ValueError("Insufficient draws for predeclared order statistic")
    return task_alpha, draws, order


def _kernel_path():
    source = Path(__file__).with_name("stats_maxima.c")
    key = hashlib.sha256(source.read_bytes() + b"-O3 -march=x86-64-v3 -ffp-contract=off").hexdigest()[:16]
    folder = Path(os.environ["WOWFS_WORK_ROOT"]) / "build/supplement-round1"
    return source, folder / f"stats-maxima-{key}.so"


@lru_cache(maxsize=1)
def _load_kernel():
    source, library = _kernel_path()
    if not library.exists():
        library.parent.mkdir(parents=True, exist_ok=True)
        temporary = library.with_name(f"{library.name}.{os.getpid()}.tmp")
        subprocess.run(
            ["gcc", "-shared", "-fPIC", "-O3", "-march=x86-64-v3", "-ffp-contract=off",
             str(source), "-o", str(temporary)],
            check=True,
        )
        os.replace(temporary, library)
    function = ctypes.CDLL(str(library)).max_abs_contrasts
    doubles = np.ctypeslib.ndpointer(dtype=np.float64, flags="C_CONTIGUOUS")
    integers = np.ctypeslib.ndpointer(dtype=np.int32, flags="C_CONTIGUOUS")
    function.argtypes = [doubles, ctypes.c_size_t, integers, doubles, ctypes.c_size_t, doubles]
    function.restype = None
    return function


def _maxima(samples, task, sd):
    selected = sd[task.representative_rows] > 0
    coefficients = task.sparse_coefficients[selected]
    indices = np.ascontiguousarray(task.sparse_indices[selected])
    representative_rows = task.rows[task.representative_rows[selected]]
    scale = np.max(np.abs(representative_rows), axis=1)
    coefficients *= (scale / sd[task.representative_rows[selected]])[:, None]
    result = np.zeros(samples.shape[1])
    _load_kernel()(samples, samples.shape[1], indices, coefficients, len(indices), result)
    return result


def _direct_maxima(samples, task, sd):
    selected = sd > 0
    if not np.any(selected):
        return np.zeros(samples.shape[1])
    projected = task.rows[selected] @ samples
    return np.max(np.abs(projected) / sd[selected, None], axis=0)


def standard_errors(task, factor):
    """Compute a_i' Sigma a_i as a squared norm, avoiding negative cancellation."""
    return np.linalg.norm(task.rows @ factor, axis=1)


def _run_max_t(task, factor, sd, rng, inner_draws, order):
    draws = rng.standard_normal((factor.shape[1], inner_draws))
    samples = np.ascontiguousarray(factor @ draws)
    maxima = _maxima(samples, task, sd)
    return float(np.partition(maxima, order - 1)[order - 1])


def _flat_bounds(mean, cov, n, family, method, alpha, seed, inner_multiplier):
    q = len(family)
    count = sum(len(task.rows) for task in family)
    if method == PRIMARY:
        bonferroni = float(student_t.isf(alpha / (2 * count), n - 1))
        task_alpha, draws, order = None, 0, None
    elif method == COMPARATOR:
        task_alpha, draws, order = inner_config(alpha, q, inner_multiplier)
    else:
        raise ValueError(f"Unknown confidence interval method: {method}")
    seed = [seed] if isinstance(seed, int) else list(seed)
    lower, upper, metadata = [], [], []
    for t, task in enumerate(family):
        factor, audit = covariance_factor(cov[t])
        sd = standard_errors(task, factor)
        critical = bonferroni if method == PRIMARY else _run_max_t(
            task, factor, sd, np.random.default_rng(np.random.SeedSequence([*seed, t])),
            draws, order,
        )
        estimate = task.rows @ mean[t]
        radii = critical * sd / math.sqrt(n)
        guard = 128 * np.finfo(float).eps * np.maximum(1, np.abs(estimate) + radii)
        lo, hi = estimate - radii - guard, estimate + radii + guard
        # Preserve only algebraic identities as deterministic. A zero sample
        # variance in any other contrast does not imply a deterministic response.
        uncertain_zero = (sd == 0) & np.any(task.rows != 0, axis=1)
        lo[uncertain_zero], hi[uncertain_zero] = -np.inf, np.inf
        lower.append(lo)
        upper.append(hi)
        metadata.append(dict(task_index=t, critical=critical, family_size=len(task.rows),
                             max_relative_directions=len(task.representative_rows),
                             zero_sample_variance=int(uncertain_zero.sum()),
                             zero_sample_variance_rows=np.flatnonzero(uncertain_zero).tolist(),
                             task_alpha=task_alpha, inner_draws=draws, quantile_order=order,
                             covariance=audit))
    return lower, upper, metadata


def build_bounds(moments, rule, alpha, method, seed, *, inner_multiplier=1):
    """Build the paper-compatible interval arrays for one frozen measured family."""
    start = time.perf_counter()
    mean = np.asarray(moments["means"], dtype=float)
    cov = np.asarray(moments["covariance"], dtype=float)
    n = int(moments["N"])
    q, dim = mean.shape
    if cov.shape != (q, dim, dim) or n < 2 or not 0 < alpha < 1 or not np.isfinite(mean).all():
        raise ValueError("Invalid response moments")
    family = prepare_family(moments, rule)
    lower, upper, metadata = _flat_bounds(mean, cov, n, family, method, alpha, seed, inner_multiplier)
    result = {}
    for key, (index, shape) in family[0].lower_shape.items():
        result[f"{key}_lower"] = np.stack([row[index].reshape(shape) for row in lower])
        result[f"{key}_upper"] = np.stack([row[index].reshape(shape) for row in upper])
    method_description = {
        PRIMARY: "Fixed-N paired Student-t with full-family Bonferroni allocation",
        COMPARATOR: "Task-wise single-step Gaussian multiplier max-t, Bonferroni across tasks",
    }
    result["manifest"] = dict(
        alpha=alpha, family_size=sum(len(task.rows) for task in family),
        critical=metadata[0]["critical"] if method == PRIMARY else [part["critical"] for part in metadata],
        N=n, df=n - 1, method=method, family="Q*(M+2*M*M); all diagonals",
        coefficient_sha256=family_hash(family), rule=dict(rule),
        reference_indices=list(moments["reference_indices"]),
        domain_sha256=canonical_hash(moments["domain"]), population_method=method_description[method],
        alpha_scope="fixed finite contrast family in one measured catalogue",
        approximation=True, seed=seed, task_diagnostics=metadata, elapsed_seconds=time.perf_counter() - start,
        numerical_guard="128 machine eps times max(1, abs(estimate)+radius), matching original evaluation",
    )
    return result

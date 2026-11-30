"""Statistical tests shared by the original benchmark reports."""

import math
import random


def paired_permutation_p(diffs: list[float], n_perm: int = 10000, seed: int = 2027) -> float:
    """Exact (when len<=14) or Monte Carlo two-sided paired sign-flip permutation p-value."""
    nz = [d for d in diffs if abs(d) > 1e-12]
    n = len(nz)
    if n == 0:
        return 1.0
    obs = abs(sum(nz))
    if n <= 14:
        total = 1 << n
        ge = 0
        for mask in range(total):
            s = 0.0
            for i, d in enumerate(nz):
                s += d if (mask & (1 << i)) else -d
            if abs(s) >= obs - 1e-12:
                ge += 1
        return ge / total
    rng = random.Random(seed)
    ge = 0
    for _ in range(n_perm):
        s = sum(d if rng.random() < 0.5 else -d for d in nz)
        if abs(s) >= obs - 1e-12:
            ge += 1
    return (ge + 1) / (n_perm + 1)


def sign_test_exact_p(wins: int, losses: int) -> float:
    """Exact two-sided binomial sign test p-value for decisive wins vs losses (ties excluded)."""
    n = wins + losses
    if n == 0:
        return 1.0
    k = min(wins, losses)
    tail = sum(math.comb(n, i) for i in range(0, k + 1)) / (2**n)
    return min(1.0, 2.0 * tail)

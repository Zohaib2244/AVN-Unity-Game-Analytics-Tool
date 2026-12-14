"""The statistics behind A/B test results: pure functions, no database.

Comparisons are Bayesian with a normal approximation (flat prior, or a prior from earlier tests):
for a variant against control it gives the difference with a 95% range, the chance the variant is
better, and the expected loss of choosing it (how much the goal metric would drop, on average, if
it is in fact worse). Unlike a fixed-horizon p-value, the chance of being better can be read every
day without the "peeking" problem growing, as long as the decision waits for the expected loss to
fall under a threshold *and* a minimum number of days.

Also here: the sample size planner, the sample ratio check (is a 50/50 test really getting 50/50?),
and capping revenue outliers so a single big spender doesn't decide a test.
"""

import math
import random

Z95 = 1.959963984540054
Z80 = 0.8416212335729143  # 80% power


def cdf(x):
    """Standard normal cumulative distribution."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def pdf(x):
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def mean_var(values):
    n = len(values)
    if n == 0:
        return 0.0, 0.0
    mean = sum(values) / n
    if n < 2:
        return mean, 0.0
    return mean, sum((value - mean) ** 2 for value in values) / (n - 1)


def cap(values, quantile=0.99):
    """Values with everything above the quantile set to it (winsorised); returns (values, cap)."""
    if not values:
        return [], None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, math.ceil(quantile * len(ordered)) - 1))
    limit = ordered[index]
    return [min(value, limit) for value in values], limit


def compare(control, variant, *, kind="mean", higher_is_better=True, prior=None):
    """Variant against control.

    control / variant: {"n": players, "sum": total, "sumsq": sum of squares} for kind "mean", or
    {"n": players, "hits": players who did it} for kind "rate". `prior` is an optional
    {"mean": expected relative change, "sd": its spread} from earlier similar tests: it pulls the
    estimate towards what those tests found when this test has little data.

    Returns None when either side has fewer than 2 players.
    """
    m0, v0, n0 = _moments(control, kind)
    m1, v1, n1 = _moments(variant, kind)
    if n0 < 2 or n1 < 2:
        return None
    diff = m1 - m0
    se = math.sqrt(v0 / n0 + v1 / n1)
    if prior and m0:
        # Normal-normal update of the absolute difference, with the prior given as a relative
        # change of the control's mean.
        prior_mean = prior["mean"] * m0
        prior_sd = max(abs(prior["sd"] * m0), 1e-12)
        if se > 0:
            weight = (1 / se**2) / (1 / se**2 + 1 / prior_sd**2)
            diff = weight * diff + (1 - weight) * prior_mean
            se = math.sqrt(1 / (1 / se**2 + 1 / prior_sd**2))
    sign = 1 if higher_is_better else -1
    if se == 0:
        better = 1.0 if sign * diff > 0 else 0.0 if sign * diff < 0 else 0.5
        loss = max(0.0, -sign * diff)
    else:
        z = sign * diff / se
        better = cdf(z)
        # E[max(0, -(sign*d))] for d ~ N(diff, se^2)
        mu = -sign * diff
        loss = mu * cdf(mu / se) + se * pdf(mu / se)
    return {
        "control": m0,
        "variant": m1,
        "difference": diff,
        "low": diff - Z95 * se,
        "high": diff + Z95 * se,
        "relative": (diff / m0) if m0 else None,
        "chance_better": better,
        "expected_loss": loss,
        "standard_error": se,
    }


def _moments(side, kind):
    n = int(side.get("n") or 0)
    if n == 0:
        return 0.0, 0.0, 0
    if kind == "rate":
        p = (side.get("hits") or 0) / n
        return p, p * (1 - p), n
    total = float(side.get("sum") or 0.0)
    mean = total / n
    if n < 2:
        return mean, 0.0, n
    sumsq = float(side.get("sumsq") or 0.0)
    variance = max(0.0, (sumsq - n * mean * mean) / (n - 1))
    return mean, variance, n


def sample_ratio(expected_weights, observed_counts):
    """Chi-square check that players split as planned. Returns (p_value, mismatch?).

    A mismatch (p < 0.001) means assignment or reporting is broken for one variant (a build
    without the key, a crash before the config event), and its results can't be trusted."""
    total = sum(observed_counts)
    weights = sum(expected_weights)
    if total < 100 or weights <= 0 or len(observed_counts) < 2:
        return None, False
    chi = 0.0
    for weight, observed in zip(expected_weights, observed_counts, strict=True):
        expected = total * weight / weights
        if expected > 0:
            chi += (observed - expected) ** 2 / expected
    p = _chi_square_sf(chi, len(observed_counts) - 1)
    return p, p < 0.001


def _chi_square_sf(x, k):
    """Survival function of the chi-square distribution (k degrees of freedom)."""
    if x <= 0:
        return 1.0
    return 1.0 - _lower_gamma(k / 2.0, x / 2.0)


def _lower_gamma(s, x):
    """Regularized lower incomplete gamma P(s, x) by series / continued fraction."""
    if x < s + 1:
        term = total = 1.0 / s
        a = s
        for _ in range(500):
            a += 1
            term *= x / a
            total += term
            if abs(term) < abs(total) * 1e-12:
                break
        return total * math.exp(-x + s * math.log(x) - math.lgamma(s))
    # continued fraction for Q, then P = 1 - Q
    b = x + 1 - s
    c = 1e300
    d = 1 / b
    h = d
    for i in range(1, 500):
        an = -i * (i - s)
        b += 2
        d = an * d + b
        d = 1e-300 if abs(d) < 1e-300 else d
        c = b + an / c
        c = 1e-300 if abs(c) < 1e-300 else c
        d = 1 / d
        delta = d * c
        h *= delta
        if abs(delta - 1) < 1e-12:
            break
    return 1.0 - math.exp(-x + s * math.log(x) - math.lgamma(s)) * h


def players_needed(*, kind, baseline, change, relative=True, sd=None, variants=2):
    """Players needed per variant to detect `change` with 80% power at 95% (two-sided).

    kind "rate": baseline is a proportion (0.35); change is points (0.05) unless relative.
    kind "mean": baseline is the mean, sd its standard deviation (required)."""
    if baseline is None or change in (None, 0):
        return None
    delta = abs(change * baseline) if relative else abs(change)
    if delta == 0:
        return None
    if kind == "rate":
        p = min(max(baseline, 1e-6), 1 - 1e-6)
        variance = p * (1 - p)
    else:
        if not sd:
            return None
        variance = sd * sd
    z = Z95 + Z80
    if variants > 2:  # Bonferroni-style correction for several comparisons against control
        z = _z_two_sided(0.05 / (variants - 1)) + Z80
    return math.ceil(2 * z * z * variance / (delta * delta))


def detectable_change(*, kind, baseline, players_per_variant, sd=None):
    """The smallest relative change a test with this many players per variant can detect."""
    if not baseline or not players_per_variant:
        return None
    if kind == "rate":
        variance = baseline * (1 - baseline)
    else:
        if not sd:
            return None
        variance = sd * sd
    z = Z95 + Z80
    return z * math.sqrt(2 * variance / players_per_variant) / abs(baseline)


def _z_two_sided(alpha):
    """The z with P(|Z| > z) = alpha, by bisection (no scipy here)."""
    low, high = 0.0, 10.0
    for _ in range(80):
        mid = (low + high) / 2
        if 2 * (1 - cdf(mid)) > alpha:
            low = mid
        else:
            high = mid
    return (low + high) / 2


def thompson_weights(
    arms, *, kind="rate", explore=0.15, draws=2000, seed=None, higher_is_better=True
):
    """Traffic shares for a self-adjusting (bandit) test: each arm gets the share of random
    draws in which it was best, mixed with `explore` spread evenly so every arm keeps learning.

    arms: [{"n":..., "hits":...}] for rates (Beta posterior) or {"n", "sum", "sumsq"} for means
    (normal posterior)."""
    if not arms:
        return []
    rng = random.Random(seed)
    wins = [0] * len(arms)
    for _ in range(draws):
        best, best_value = 0, -math.inf
        for index, arm in enumerate(arms):
            if kind == "rate":
                value = rng.betavariate(
                    1 + (arm.get("hits") or 0), 1 + (arm.get("n") or 0) - (arm.get("hits") or 0)
                )
            else:
                mean, variance, n = _moments(arm, "mean")
                value = rng.gauss(mean, math.sqrt(variance / n) if n > 1 else 1e9)
            if not higher_is_better:
                value = -value
            if value > best_value:
                best, best_value = index, value
        wins[best] += 1
    share = explore / len(arms)
    return [share + (1 - explore) * win / draws for win in wins]

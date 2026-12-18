"""Continuous mixture CRPS, Grimit et al. (2006), doi:10.1256/qj.05.235.

https://scoringrules.readthedocs.io/en/latest/generated/scoringrules.crps_mixnorm.html
Evaluation separately integrates the integer-high CDF using the existing scorer.
"""


def normal_mixture_crps(weights, means, scales, observations):
    import torch

    def absolute_normal(delta, sd):
        z = delta / sd
        return delta * torch.erf(z / 2**0.5) + sd * (2 / 3.141592653589793) ** 0.5 * torch.exp(
            -z * z / 2
        )

    first = (weights * absolute_normal(observations[:, None] - means, scales)).sum(-1)
    delta = means[:, :, None] - means[:, None, :]
    pair_sd = (scales[:, :, None] ** 2 + scales[:, None, :] ** 2).sqrt()
    second = (weights[:, :, None] * weights[:, None, :] * absolute_normal(delta, pair_sd)).sum(
        (-1, -2)
    )
    return first - 0.5 * second

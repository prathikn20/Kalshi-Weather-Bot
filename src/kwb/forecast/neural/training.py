"""Deterministic date-balanced two-stage CPU training; torch is always lazy."""

from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from math import ceil
from multiprocessing import get_context

from kwb.forecast.baselines import NoPrediction
from kwb.forecast.neural.config import STATIONS

_THREADS_SET = False


def deterministic(seed):
    import random

    import numpy as np
    import torch

    global _THREADS_SET
    if not _THREADS_SET:
        torch.set_num_threads(1)
        torch.set_num_interop_threads(1)
        _THREADS_SET = True
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    torch.use_deterministic_algorithms(True)


def split_training_dates(rows):
    days = sorted({r.day for r in rows})
    split = len(days) - ceil(len(days) * 0.15)
    if split < 90 or len(days) - split < 15:
        raise NoPrediction("fewer than 90 training or 15 early-stopping dates")
    first = set(days[:split])
    return tuple(r for r in rows if r.day in first), tuple(r for r in rows if r.day not in first)


def scaling(rows):
    import torch

    x, mask, _, _, _, weight = tensors(rows)
    # Date balance applies separately to each eligible column.
    effective = mask * weight[:, None]
    mass = effective.sum(0)
    mean = (x * effective).sum(0) / mass.clamp_min(1)
    variance = (((x - mean) ** 2) * effective).sum(0) / mass.clamp_min(1)
    sd = variance.sqrt()
    sd = torch.where(sd == 0, torch.ones_like(sd), sd)
    return mean, sd


def tensors(rows):
    import torch

    counts = Counter(r.day for r in rows)
    return (
        torch.tensor([r.values for r in rows], dtype=torch.float64),
        torch.tensor([r.eligible for r in rows], dtype=torch.float64),
        torch.tensor([STATIONS.index(r.station) for r in rows], dtype=torch.int64),
        torch.tensor([r.anchor for r in rows], dtype=torch.float64),
        torch.tensor([r.label for r in rows], dtype=torch.float64),
        torch.tensor([1 / (len(counts) * counts[r.day]) for r in rows], dtype=torch.float64),
    )


def build_network(config, width):
    import torch
    from torch import nn

    class Network(nn.Module):
        def __init__(self):
            super().__init__()
            self.embedding = nn.Embedding(len(STATIONS), 4) if config.station_embedding else None
            sizes = (width + (4 if self.embedding is not None else 0), *config.hidden_layers)
            layers = []
            for a, b in zip(sizes[:-1], sizes[1:], strict=True):
                layers.extend((nn.Linear(a, b), nn.SiLU()))
            self.hidden = nn.Sequential(*layers)
            self.output = nn.Linear(sizes[-1], 2 if config.output == "normal" else 6)
            self.double()
            for layer in self.hidden:
                if isinstance(layer, nn.Linear):
                    nn.init.xavier_uniform_(layer.weight)
                    nn.init.zeros_(layer.bias)
            if self.embedding is not None:
                nn.init.normal_(self.embedding.weight, std=0.1)
            nn.init.zeros_(self.output.weight)
            nn.init.zeros_(self.output.bias)
            with torch.no_grad():
                raw_sd = torch.log(torch.expm1(torch.tensor(1.9)))
                if config.output == "normal":
                    self.output.bias[1] = raw_sd
                else:
                    self.output.bias[:2] = torch.tensor([-0.5, 0.5])
                    self.output.bias[2:4] = raw_sd

        def forward(self, x, station, anchor):
            if self.embedding is not None:
                x = torch.cat((x, self.embedding(station)), dim=-1)
            out = self.output(self.hidden(x))
            if config.output == "normal":
                return (
                    torch.ones_like(out[:, :1]),
                    anchor[:, None] + out[:, :1],
                    0.1 + nn.functional.softplus(out[:, 1:2]),
                )
            return (
                out[:, 4:6].softmax(-1),
                anchor[:, None] + out[:, :2],
                0.1 + nn.functional.softplus(out[:, 2:4]),
            )

    return Network()


def optimizer(model):
    import torch

    return torch.optim.AdamW(
        model.parameters(), lr=0.01, betas=(0.9, 0.999), eps=1e-8, weight_decay=1e-4
    )


def objective(model, data, mean, sd):
    from kwb.forecast.neural.loss import normal_mixture_crps

    x, mask, station, anchor, y, weight = data
    w, m, s = model(((x - mean) / sd) * mask, station, anchor)
    return (normal_mixture_crps(w, m, s, y) * weight).sum()


def step(model, opt, data, mean, sd):
    import torch

    opt.zero_grad()
    loss = objective(model, data, mean, sd)
    if not torch.isfinite(loss):
        raise NoPrediction("nonfinite neural objective")
    loss.backward()
    torch.nn.utils.clip_grad_norm_(model.parameters(), 10, error_if_nonfinite=True)
    opt.step()
    return float(loss.detach())


def fit_seed(job):
    import torch

    rows, config, seed = job
    first, holdout = split_training_dates(rows)
    deterministic(seed)
    model = build_network(config, len(rows[0].values))
    opt = optimizer(model)
    mean, sd = scaling(first)
    training, monitor = tensors(first), tensors(holdout)
    best = float("inf")
    best_epoch = 0
    stale = 0
    for epoch in range(1, 401):
        step(model, opt, training, mean, sd)
        with torch.no_grad():
            value = float(objective(model, monitor, mean, sd))
        if not torch.isfinite(torch.tensor(value)):
            raise NoPrediction("nonfinite early-stopping objective")
        if value < best - 1e-5:
            best, best_epoch, stale = value, epoch, 0
        else:
            stale += 1
        if stale >= 30:
            break
    stage1_epochs = epoch
    # Restart initialization and optimizer; ALL currently visible dates enter stage two.
    deterministic(seed)
    model = build_network(config, len(rows[0].values))
    opt = optimizer(model)
    mean, sd = scaling(rows)
    training = tensors(rows)
    epochs = max(1, best_epoch)
    for _ in range(epochs):
        step(model, opt, training, mean, sd)
    state = {k: v.detach().tolist() for k, v in model.state_dict().items()}
    return dict(
        seed=seed,
        best_epoch=best_epoch,
        stage1_epochs=stage1_epochs,
        hit_limit=stage1_epochs == 400,
        stage2_epochs=epochs,
        training_dates=[str(d) for d in sorted({r.day for r in first})],
        monitor_dates=[str(d) for d in sorted({r.day for r in holdout})],
        stage2_dates=[str(d) for d in sorted({r.day for r in rows})],
        stage2_row_count=len(rows),
        centers=mean.tolist(),
        scales=sd.tolist(),
        state=state,
    )


def fit_ensemble(rows, config, *, workers=1):
    jobs = [(rows, config, seed) for seed in config.seeds]
    if workers == 1:
        return [fit_seed(job) for job in jobs]
    with ProcessPoolExecutor(max_workers=workers, mp_context=get_context("spawn")) as pool:
        return list(pool.map(fit_seed, jobs))


def load_network(fit, config):
    import torch

    model = build_network(config, len(fit["centers"]))
    model.load_state_dict(
        {k: torch.tensor(v, dtype=torch.float64) for k, v in fit["state"].items()}
    )
    model.eval()
    return model


def predict_components(model, fit, row):
    import torch

    x = torch.tensor([row.values], dtype=torch.float64)
    mask = torch.tensor([row.eligible], dtype=torch.float64)
    mean = torch.tensor(fit["centers"], dtype=torch.float64)
    sd = torch.tensor(fit["scales"], dtype=torch.float64)
    with torch.no_grad():
        w, m, s = model(
            ((x - mean) / sd) * mask,
            torch.tensor([STATIONS.index(row.station)]),
            torch.tensor([row.anchor], dtype=torch.float64),
        )
    return w[0].tolist(), m[0].tolist(), s[0].tolist()

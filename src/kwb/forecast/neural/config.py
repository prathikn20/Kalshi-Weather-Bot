"""Preregistered neural recipes; importing recipes needs no numerical libraries."""

from dataclasses import asdict, dataclass

STATIONS = ("KNYC", "KAUS", "KMDW", "KDEN", "KLAX", "KMIA", "KPHL")
SEEDS = tuple(range(20261217, 20261222))


@dataclass(frozen=True)
class NeuralConfig:
    feature_set: str
    hidden_layers: tuple[int, ...]
    output: str
    seeds: tuple[int, ...] = SEEDS
    station_embedding: bool = True
    rolling_errors: bool = True

    def __post_init__(self):
        if (
            self.feature_set not in ("S", "L")
            or self.hidden_layers not in ((32,), (64, 32))
            or self.output not in ("normal", "mixture")
            or not self.seeds
            or any(type(s) is not int for s in self.seeds)
        ):
            raise ValueError("Invalid neural recipe")

    @property
    def name(self):
        return f"{self.feature_set}-{'-'.join(map(str, self.hidden_layers))}-{self.output}"

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, value):
        return cls(
            **{
                **value,
                "hidden_layers": tuple(value["hidden_layers"]),
                "seeds": tuple(value["seeds"]),
            }
        )


CANDIDATES = tuple(
    NeuralConfig(f, h, o)
    for f in ("S", "L")
    for h in ((32,), (64, 32))
    for o in ("normal", "mixture")
)

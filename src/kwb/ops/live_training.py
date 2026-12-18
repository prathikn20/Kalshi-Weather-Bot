"""Audit new fits and describe late changes without replacing committed weights."""

from kwb.ops.live_features import canonical_training_hash, canonical_training_rows


def training_rows(features, quarter, config):
    from kwb.forecast.baselines import decision_time

    return features.training_rows(
        quarter,
        decision_time(quarter),
        feature_set=config.feature_set,
        rolling_errors=config.rolling_errors,
    )


class AuditedFeatures:
    def __init__(self, features):
        self.features = features
        self.documents = {}
        self.hashes = {}

    def __getattr__(self, name):
        return getattr(self.features, name)

    def training_rows(self, quarter, *args, **kwargs):
        rows = self.features.training_rows(quarter, *args, **kwargs)
        digest = canonical_training_hash(rows)
        if quarter in self.hashes and self.hashes[quarter] != digest:
            raise ValueError("Training rows changed while weights were being created")
        self.hashes[quarter] = digest
        self.documents[quarter] = dict(format_version=1, rows=canonical_training_rows(rows))
        return rows


def changed_rows(reference, rebuilt):
    old = {(r["station"], r["day"]): r for r in reference}
    new = {(r["station"], r["day"]): r for r in rebuilt}
    return [
        dict(station=key[0], day=key[1], first=old.get(key), rebuilt=new.get(key))
        for key in sorted(old.keys() | new.keys())
        if old.get(key) != new.get(key)
    ]


def committed_fit_warning(store, quarter, config, features, stored_hash, rebuilt_hash, day):
    snapshot, original = store.get_fit_training_reference(quarter)
    if snapshot is None:
        from kwb.forecast.baselines import decision_time
        from kwb.ops.live_log import feature_engine

        first = training_rows(feature_engine(original, decision_time(quarter)), quarter, config)
        snapshot = dict(format_version=1, rows=canonical_training_rows(first))
    if snapshot["format_version"] != 1:
        raise ValueError("Unsupported canonical training reference format")
    current = canonical_training_rows(training_rows(features, quarter, config))
    return dict(
        kind="committed_training_hash_changed",
        quarter=str(quarter),
        day=str(day),
        stored_hash=stored_hash,
        rebuilt_hash=rebuilt_hash,
        rows=changed_rows(snapshot["rows"], current),
    )

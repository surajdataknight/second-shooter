"""grouping scores against labeled bursts: pair precision and recall, mixed and fragmented groups."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass


@dataclass
class GroupingScore:
    photos: int
    true_pairs: int
    predicted_pairs: int
    correct_pairs: int
    false_merges: int
    false_splits: int
    mixed_groups: int
    fragmented_bursts: int

    @property
    def precision(self) -> float | None:
        return self.correct_pairs / self.predicted_pairs if self.predicted_pairs else None

    @property
    def recall(self) -> float | None:
        return self.correct_pairs / self.true_pairs if self.true_pairs else None


def _pairs(n: int) -> int:
    return n * (n - 1) // 2


def score_grouping(truth: dict[str, str], predicted: dict[str, object]) -> GroupingScore:
    """truth and predicted map photo id to a burst or group label; only photos in both count."""
    ids = [pid for pid in truth if pid in predicted]
    cells = Counter((truth[pid], predicted[pid]) for pid in ids)
    true_sizes = Counter(truth[pid] for pid in ids)
    pred_sizes = Counter(predicted[pid] for pid in ids)
    correct = sum(_pairs(n) for n in cells.values())
    true_pairs = sum(_pairs(n) for n in true_sizes.values())
    pred_pairs = sum(_pairs(n) for n in pred_sizes.values())
    bursts_in_group: dict[object, set] = defaultdict(set)
    groups_in_burst: dict[str, set] = defaultdict(set)
    for t, p in cells:
        bursts_in_group[p].add(t)
        groups_in_burst[t].add(p)
    return GroupingScore(
        photos=len(ids),
        true_pairs=true_pairs,
        predicted_pairs=pred_pairs,
        correct_pairs=correct,
        false_merges=pred_pairs - correct,
        false_splits=true_pairs - correct,
        mixed_groups=sum(1 for s in bursts_in_group.values() if len(s) > 1),
        fragmented_bursts=sum(1 for s in groups_in_burst.values() if len(s) > 1),
    )

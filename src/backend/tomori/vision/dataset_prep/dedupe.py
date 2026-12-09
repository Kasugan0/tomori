"""精确与感知哈希去重及样本谱系传播。"""

from __future__ import annotations

from collections import Counter, defaultdict
from math import isclose
from typing import Any

from tomori.vision.dataset_prep.models import SourceStats, _ImageSample


class _UnionFind:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            if ra < rb:
                self.parent[rb] = ra
            else:
                self.parent[ra] = rb


def _sample_rank_key(s: _ImageSample) -> tuple[int, int, str, str]:
    """选择聚簇代表样本时的优先级：优先非预增广原图、标注框更多、路径更靠前."""
    return (
        1 if s.is_preaugmented else 0,
        -len(s.boxes),
        s.source_name,
        str(s.image_path),
    )


def _same_boxes(
    left: list[tuple[int, float, float, float, float]],
    right: list[tuple[int, float, float, float, float]],
) -> bool:
    if len(left) != len(right):
        return False
    matches: dict[int, int] = {}

    def assign(i: int, seen: set[int]) -> bool:
        for j, candidate in enumerate(right):
            if j in seen or left[i][0] != candidate[0]:
                continue
            if not all(
                isclose(a, b, rel_tol=0.0, abs_tol=1e-9)
                for a, b in zip(left[i][1:], candidate[1:], strict=True)
            ):
                continue
            seen.add(j)
            if j not in matches or assign(matches[j], seen):
                matches[j] = i
                return True
        return False

    return all(assign(i, set()) for i in range(len(left)))


def _dedupe_exact_and_rf(
    samples: list[_ImageSample],
    *,
    dedupe_rf_siblings: bool,
    stats_by_source: dict[str, SourceStats],
) -> list[_ImageSample]:
    """精确 SHA256 去重与 Roboflow `.rf.` 同源多副本标记/可选去重."""
    if not samples:
        return []

    rf_counts: Counter[tuple[str, str]] = Counter(
        key for sample in samples for key in sample.lineage_rf_keys
    )
    # 先按文件 SHA256 精确去重（保留优先级最高的代表样本）
    sha_groups: dict[str, list[int]] = defaultdict(list)
    for idx, s in enumerate(samples):
        sha_groups[s.content_sha256].append(idx)

    after_sha: list[_ImageSample] = []
    for sha in sorted(sha_groups):
        idxs = sorted(sha_groups[sha], key=lambda i: _sample_rank_key(samples[i]))
        representative = samples[idxs[0]]
        for dup_i in idxs[1:]:
            duplicate = samples[dup_i]
            if not _same_boxes(representative.boxes, duplicate.boxes):
                raise ValueError(
                    f"相同图片的标注冲突: {representative.image_path} "
                    f"和 {duplicate.image_path}"
                )
        after_sha.append(representative)
        for dup_i in idxs[1:]:
            representative.merge_lineage(samples[dup_i])
            stats_by_source[samples[dup_i].source_name].deduped_sha256 += 1

    # 统计同一 (source_name, rf_orig_stem) 出现次数：>1 说明存在 Roboflow 多副本增广簇
    for s in after_sha:
        if any(rf_counts[key] > 1 for key in s.lineage_rf_keys):
            s.is_preaugmented = True
            s.val_test_eligible = False

    if not dedupe_rf_siblings:
        return after_sha

    rf_uf = _UnionFind(len(after_sha))
    first_by_rf: dict[tuple[str, str], int] = {}
    for idx, s in enumerate(after_sha):
        for key in sorted(s.lineage_rf_keys):
            prev = first_by_rf.get(key)
            if prev is not None:
                rf_uf.union(prev, idx)
            else:
                first_by_rf[key] = idx

    rf_components: dict[int, list[int]] = defaultdict(list)
    for idx in range(len(after_sha)):
        rf_components[rf_uf.find(idx)].append(idx)
    kept: list[_ImageSample] = []
    for root in sorted(rf_components):
        idxs = sorted(rf_components[root], key=lambda i: _sample_rank_key(after_sha[i]))
        representative = after_sha[idxs[0]]
        kept.append(representative)
        for dup_i in idxs[1:]:
            representative.merge_lineage(after_sha[dup_i])
            stats_by_source[after_sha[dup_i].source_name].deduped_rf_siblings += 1
    return kept


def _cluster_and_dedupe_phash(
    samples: list[_ImageSample],
    *,
    phash_threshold: int,
    dedupe: bool,
    stats_by_source: dict[str, SourceStats],
) -> list[_ImageSample]:
    """用向量化 64-bit pHash Hamming 距离做近重复聚簇（可选删除冗余副本）。"""
    if not samples:
        return []

    np: Any = __import__("numpy")
    n = len(samples)
    uf = _UnionFind(n)
    exact_buckets: dict[int, int] = {}
    for idx, s in enumerate(samples):
        for value in sorted(s.lineage_phashes):
            first = exact_buckets.get(value)
            if first is not None:
                uf.union(first, idx)
            else:
                exact_buckets[value] = idx
    unique_hashes = list(exact_buckets)
    hashes = np.array(unique_hashes, dtype=np.uint64)

    if phash_threshold > 0 and len(unique_hashes) > 1:
        u_hashes = hashes
        m = len(unique_hashes)
        chunk_size = 512
        for start in range(0, m, chunk_size):
            end = min(m, start + chunk_size)
            block = u_hashes[start:end, None] ^ u_hashes[None, :]
            dists = np.bitwise_count(block)
            rows, cols = np.where(dists <= phash_threshold)
            for r_off, c_idx in zip(rows.tolist(), cols.tolist(), strict=True):
                u_i = start + r_off
                if c_idx > u_i:
                    uf.union(
                        exact_buckets[unique_hashes[u_i]],
                        exact_buckets[unique_hashes[c_idx]],
                    )

    clusters: dict[int, list[int]] = defaultdict(list)
    for idx in range(n):
        root = uf.find(idx)
        samples[idx].phash_cluster = root
        clusters[root].append(idx)

    if not dedupe:
        return _propagate_lineage(samples)

    kept: list[_ImageSample] = []
    for root in sorted(clusters):
        member_indices = sorted(
            clusters[root], key=lambda i: _sample_rank_key(samples[i])
        )
        representative = samples[member_indices[0]]
        kept.append(representative)
        for dup_idx in member_indices[1:]:
            representative.merge_lineage(samples[dup_idx])
            stats_by_source[samples[dup_idx].source_name].deduped_phash += 1
    return _propagate_lineage(kept)


def _propagate_lineage(samples: list[_ImageSample]) -> list[_ImageSample]:
    uf = _UnionFind(len(samples))
    seen: dict[tuple[Any, ...], int] = {}
    for idx, sample in enumerate(samples):
        keys: set[tuple[Any, ...]] = {
            *(("video", *key) for key in sample.lineage_video_keys),
            *(("rf", *key) for key in sample.lineage_rf_keys),
        }
        if sample.phash_cluster >= 0:
            keys.add(("phash", sample.phash_cluster))
        if sample.content_sha256:
            keys.add(("sha", sample.content_sha256))
        for key in keys:
            if key in seen:
                uf.union(seen[key], idx)
            else:
                seen[key] = idx
    components: dict[int, list[_ImageSample]] = defaultdict(list)
    for idx, sample in enumerate(samples):
        components[uf.find(idx)].append(sample)
    for members in components.values():
        representative = members[0]
        for sample in members[1:]:
            representative.merge_lineage(sample)
        for sample in members[1:]:
            sample.merge_lineage(representative)
    return samples

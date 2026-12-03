"""整册核查分析：逐张照片枚举依据对并生成核查清单。

入选依据对的两个必要条件（同时满足）：
1. 两条依据的年份区间（含首尾）有交集：max(起) <= min(止)；
2. 各自沿引用图追溯到的原件集合互不重叠（没有共同原件）。

没有任何入选依据对的照片，在清单中输出一行“待补证”标记。

本模块同时提供两种入口：
- analyze_rows：对整册依据一次性分析（首页即时状态、旧版快照预览）；
- analyze_photo：只分析单张照片的依据，供制表流式取数使用——
  调用方每次只持有“一张照片的依据、计算结果”，工作内存不随整册规模膨胀。
"""

from __future__ import annotations

import json
from typing import Any

from .csv_format import STATUS_PAIR, STATUS_PENDING, render_checklist
from .graph import build_nodes, natural_key, trace_originals


def _coerce_records(rows: list[dict | Any]) -> list[dict]:
    """兼容 SQLite Row、快照 JSON 字典（refs_json）与已带 refs 的字典。"""
    records: list[dict] = []
    for row in rows:
        if hasattr(row, "keys") and not isinstance(row, dict):
            row = dict(row)
        record = dict(row)
        if "refs" not in record or record["refs"] is None:
            raw = record.get("refs_json") or "[]"
            if isinstance(raw, str):
                try:
                    record["refs"] = json.loads(raw)
                except json.JSONDecodeError:
                    record["refs"] = []
            else:
                record["refs"] = raw
        records.append(record)
    return records


def _pairs_for_photo(
    photo: str,
    keys: list[tuple[str, str]],
    nodes,
    originals,
    chains,
) -> list[dict]:
    """枚举一张照片内所有入选依据对（年份相交且追溯原件互不重叠）。"""
    photo_pairs: list[dict] = []
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            node_a = nodes[keys[i]]
            node_b = nodes[keys[j]]
            overlap_start = max(node_a.year_start, node_b.year_start)
            overlap_end = min(node_a.year_end, node_b.year_end)
            if overlap_start > overlap_end:
                continue  # 年份区间无交集（含首尾判定）

            originals_a = set(originals[keys[i]])
            originals_b = set(originals[keys[j]])
            if originals_a & originals_b:
                continue  # 追溯到同一原件，不构成独立证据链冲突

            photo_pairs.append(
                {
                    "photo_no": photo,
                    "basis_a": node_a.basis_no,
                    "basis_b": node_b.basis_no,
                    "year_a": f"{node_a.year_start}-{node_a.year_end}",
                    "year_b": f"{node_b.year_start}-{node_b.year_end}",
                    "overlap_start": overlap_start,
                    "overlap_end": overlap_end,
                    "overlap_range": f"{overlap_start}-{overlap_end}",
                    "originals_a": ";".join(originals[keys[i]]),
                    "originals_b": ";".join(originals[keys[j]]),
                    "chain_a": " | ".join(chains[keys[i]]),
                    "chain_b": " | ".join(chains[keys[j]]),
                }
            )
    return photo_pairs


def _node_details(keys: list[tuple[str, str]], nodes, originals, chains) -> list[dict]:
    return [
        {
            "basis_no": nodes[key].basis_no,
            "year_start": nodes[key].year_start,
            "year_end": nodes[key].year_end,
            "year_range": f"{nodes[key].year_start}-{nodes[key].year_end}",
            "refs": list(nodes[key].refs),
            "is_original": not nodes[key].refs,
            "originals": list(originals[key]),
            "chains": chains[key],
        }
        for key in keys
    ]


def analyze_rows(rows: list[dict | Any]) -> dict[str, Any]:
    """整册一次性分析（保持原有行为，供首页状态与旧快照预览使用）。"""
    records = _coerce_records(rows)
    nodes = build_nodes(records)
    originals, chains = trace_originals(nodes)

    photo_numbers = sorted({key[0] for key in nodes}, key=natural_key)
    pair_records: list[dict] = []
    pending: list[dict] = []
    photo_details: list[dict] = []

    for photo in photo_numbers:
        keys = sorted(
            (key for key in nodes if key[0] == photo),
            key=lambda key: natural_key(key[1]),
        )
        photo_pairs = _pairs_for_photo(photo, keys, nodes, originals, chains)
        pair_records.extend(photo_pairs)

        node_details = _node_details(keys, nodes, originals, chains)

        if photo_pairs:
            photo_details.append(
                {
                    "photo_no": photo,
                    "basis_count": len(keys),
                    "has_pairs": True,
                    "nodes": node_details,
                    "pairs": photo_pairs,
                }
            )
        else:
            pending.append({"photo_no": photo, "basis_count": len(keys)})
            photo_details.append(
                {
                    "photo_no": photo,
                    "basis_count": len(keys),
                    "has_pairs": False,
                    "nodes": node_details,
                    "pairs": [],
                }
            )

    return {
        "photo_count": len(photo_numbers),
        "basis_count": len(nodes),
        "pair_count": len(pair_records),
        "pending_count": len(pending),
        "pairs": pair_records,
        "pending": pending,
        "photos": photo_details,
    }


def analyze_photo(rows: list[dict | Any]) -> dict[str, Any]:
    """只分析单张照片的依据（流式制表使用）。

    工作内存仅包含这张照片的节点、追溯结果与其依据对；调用方处理完一张即可释放。
    返回：
      {photo_no, basis_count, pairs: [...同 analyze_rows 的 pair 结构...],
       pending: {"photo_no", "basis_count"} | None}
    """
    records = _coerce_records(rows)
    nodes = build_nodes(records)
    if not nodes:
        raise ValueError("单张照片分析收到空依据集")
    photos = {key[0] for key in nodes}
    if len(photos) != 1:
        raise ValueError(f"analyze_photo 只接受单张照片的依据，收到 {sorted(photos)}")
    photo = photos.pop()
    originals, chains = trace_originals(nodes)
    keys = sorted(nodes, key=lambda key: natural_key(key[1]))
    pairs = _pairs_for_photo(photo, keys, nodes, originals, chains)
    return {
        "photo_no": photo,
        "basis_count": len(keys),
        "pairs": pairs,
        "pending": None if pairs else {"photo_no": photo, "basis_count": len(keys)},
    }


def pair_checklist_dict(pair: dict) -> dict[str, str]:
    """单个依据对 → 与 CHECKLIST_HEADERS 对齐的清单行。"""
    return {
        "照片号": pair["photo_no"],
        "核查状态": STATUS_PAIR,
        "依据号A": pair["basis_a"],
        "依据号B": pair["basis_b"],
        "重合起始年": pair["overlap_start"],
        "重合结束年": pair["overlap_end"],
        "重合年份区间": pair["overlap_range"],
        "追溯原件号A": pair["originals_a"],
        "追溯原件号B": pair["originals_b"],
        "追溯路径A": pair["chain_a"],
        "追溯路径B": pair["chain_b"],
        "说明": "年份区间相交且追溯原件互不重叠，需调阅双方原件补查",
    }


def pending_checklist_dict(item: dict) -> dict[str, str]:
    """单个待补证项 → 与 CHECKLIST_HEADERS 对齐的清单行。"""
    return {
        "照片号": item["photo_no"],
        "核查状态": STATUS_PENDING,
        "依据号A": "",
        "依据号B": "",
        "重合起始年": "",
        "重合结束年": "",
        "重合年份区间": "",
        "追溯原件号A": "",
        "追溯原件号B": "",
        "追溯路径A": "",
        "追溯路径B": "",
        "说明": f"现有依据 {item['basis_count']} 条，未发现满足条件的依据对，需补充依据或原件线索",
    }


def checklist_dicts(analysis: dict[str, Any]) -> list[dict[str, str]]:
    """把分析结果转成与 CHECKLIST_HEADERS 对齐的行记录（依据对在前、待补证在后）。"""
    records: list[dict[str, str]] = [pair_checklist_dict(pair) for pair in analysis["pairs"]]
    records.extend(pending_checklist_dict(item) for item in analysis["pending"])
    return records


def build_checklist_csv(rows: list[dict | Any]) -> tuple[str, dict[str, int]]:
    """从依据行直接生成清单 CSV 与统计（旧版整册快照/即时导出路径）。"""
    analysis = analyze_rows(rows)
    csv_text = render_checklist(checklist_dicts(analysis))
    stats = {
        "photo_count": analysis["photo_count"],
        "basis_count": analysis["basis_count"],
        "pair_count": analysis["pair_count"],
        "pending_count": analysis["pending_count"],
    }
    return csv_text, stats

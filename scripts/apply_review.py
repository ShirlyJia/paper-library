"""Apply one run's reviewed decisions to the catalogue, decision log and family registry.

Input (JSON), each list optional:
  {"date": "YYYY-MM-DD",
   "included":  [{"paper": {...}, "qualityReview": {...},
                  "valueAssessment": {"decision": "include", "closestId": "库内对照 ID，无对照时改填 coverageGap",
                    "comparison": "比已有证据多回答什么", "countercheck": "最强反证及缩小后仍成立的结论",
                    "priorJudgment": "只用已有证据能作出什么判断", "reason": "哪项选择因此改变及依据"},
                  "brief": "主要发现及适用条件", "readingValue": "这项证据能帮助读者判断什么",
                  "whyNow": "进入看点才填，本期为什么值得展开", "name": "简称（可选）", "family": "Name"}],
   "corrected": [{"paper": {...}, "qualityReview": {...}, "brief": "一句话：改了什么", "reason": "..."}],
   "deferred":  [{"id", "title", "url", "sourceUpdated", "reason", "qualityReview"?}],
   "excluded":  [{"id", "title", "url", "sourceUpdated", "reason"}],
   "withdrawn": [{"id", "decision": "deferred|excluded", "reason", "restoreWhen", "qualityReview": {...}, "valueAssessment": {...}}]}

Important family releases without a paper use familyRelease=true and family on included/corrected
entries. See research/COLLECTION.md for the evidence, transfer and restoration rules.
Use --dry-run to compare findings with prior evidence before applying. Run `npm run record:updates`
only for catalogue changes, then `npm run check`. `npm run collect:finish` uses the same review file.
"""
import argparse
import copy
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REVIEW_FIELDS = ["claim", "contribution", "evidence", "limitations", "value", "reproducibility",
                 "conclusion", "sources", "readScope"]
CONCLUSIONS = {"证据已支持", "有迹象但证据不足", "现有证据不支持"}
PAPER_FIELDS = ["id", "title", "date", "updated", "category", "section", "topicId", "status", "venue", "summary", "url"]


def check_review(review, paper_id):
    """New inclusions and method/result corrections need a completed full-text review (COLLECTION.md)."""
    if (review or {}).get("reviewStatus") != "completed":
        raise ValueError(f"{paper_id} 缺少 reviewStatus=completed 的质量审核；只读摘要请改为 deferred")
    missing = [field for field in REVIEW_FIELDS if not review.get(field)
               or (isinstance(review[field], str) and not review[field].strip())]
    if missing:
        raise ValueError(f"{paper_id} 质量审核缺少字段：{', '.join(missing)}")
    if review["conclusion"] not in CONCLUSIONS:
        raise ValueError(f"{paper_id} conclusion 必须是：{' / '.join(sorted(CONCLUSIONS))}")


def check_value(assessment, paper_id, expected):
    """Evidence support alone is not an inclusion decision; require an explicit value comparison."""
    if not isinstance(assessment, dict) or assessment.get("decision") != expected:
        raise ValueError(f"{paper_id} 缺少 valueAssessment.decision={expected} 的价值筛选")
    for field in ("comparison", "reason"):
        if not isinstance(assessment.get(field), str) or not assessment[field].strip():
            raise ValueError(f"{paper_id} 价值筛选缺少 {field}")


def check_increment(entry, retained_ids, *, restoring=False, revising_release=False):
    """Check the reviewer's evidence trail. Never rank papers by metadata or a numeric score."""
    paper = entry["paper"]
    key = paper["id"]
    value = entry.get("valueAssessment")
    check_value(value, key, "include")
    ref = value.get("closestId")
    if ("closestId" in value) == ("coverageGap" in value):
        raise ValueError(f"{key} 请在 closestId 和 coverageGap 中选填一项")
    if "closestId" in value and (not isinstance(ref, str) or ref not in retained_ids or (ref == key and not revising_release)):
        raise ValueError(f"{key} 的 closestId 须指向本轮后仍公开的库内前作")
    fields = ["comparison", "reason", "countercheck", "priorJudgment"]
    if "coverageGap" in value:
        fields.append("coverageGap")
    if paper["topicId"] == "llm-efficiency-transfer" or "transferEvidence" in value:
        fields.append("transferEvidence")
    if restoring:
        fields.append("restorationEvidence")
    for field in fields:
        if not isinstance(value.get(field), str) or not value[field].strip():
            raise ValueError(f"{key} 价值筛选缺少 {field}")
    if len({value[field].strip() for field in fields}) != len(fields):
        raise ValueError(f"{key} 原有判断、对照、反证、研究用途及补充依据不能重复")
    # A failed replication and a measured counterexample can both be supported findings.
    if entry["qualityReview"]["conclusion"] != "证据已支持":
        raise ValueError(f"{key} 请限定到证据已支持的独立发现，仍缺关键证据则暂缓")


def check_reading_value(entry):
    value = entry.get("readingValue")
    if not isinstance(value, str) or not value.strip() or value.strip() == (entry.get("brief") or "").strip():
        raise ValueError(f"{entry['paper']['id']} 缺少独立的 readingValue，请写明具体研究用途或选择依据")


def check_family_release(entry):
    """Only an explicitly reviewed release can use the non-paper section."""
    paper = entry["paper"]
    key, family = paper["id"], entry.get("family")
    if entry.get("familyRelease") is not True or not isinstance(family, str) or not family.strip() or family != family.strip():
        raise ValueError(f"{key} 家族动态须明确填写 family 和 familyRelease=true")
    if paper["status"] != "report" or is_briefing_paper(paper):
        raise ValueError(f"{key} 有研究正文的版本按论文收录，不重复列入模型家族动态")
    if any(word in paper["venue"].casefold() for word in ("榜单", "leaderboard")):
        raise ValueError(f"{key} 榜单更新不能作为模型家族发布")
    sources = entry["qualityReview"]["sources"]
    if not isinstance(sources, list) or paper["url"] not in sources:
        raise ValueError(f"{key} 请在审核来源中列入官方发布链接")
    check_reading_value(entry)


def decision(entry, kind, date, reason):
    paper = entry.get("paper", entry)
    record = {"id": paper["id"], "title": paper["title"], "url": paper["url"],
              "sourceUpdated": entry.get("sourceUpdated") or paper.get("updated") or paper.get("date"),
              "decision": kind, "reviewedAt": date, "reason": reason}
    if not record["reason"]:
        raise ValueError(f"{record['id']} 缺少决定理由")
    if entry.get("qualityReview"):
        record["qualityReview"] = entry["qualityReview"]
    if entry.get("valueAssessment"):
        record["valueAssessment"] = entry["valueAssessment"]
    if entry.get("readingValue"):
        record["readingValue"] = entry["readingValue"].strip()
    if entry.get("familyRelease") and kind in ("included", "existing"):
        record.update(family=entry["family"], familyRelease=True)
    if (kind == "included" or record.get("familyRelease")) and entry.get("brief"):
        record["brief"] = entry["brief"].strip()
    if entry.get("restoreWhen"):
        record["restoreWhen"] = entry["restoreWhen"]
    return record


def apply(bundle, catalogue, decisions, registry, archive=None):
    date = bundle["date"]
    papers = {p["id"]: p for p in catalogue["papers"]}
    retained_ids = papers.keys() - {row["id"] for row in bundle.get("withdrawn", [])}
    archived_ids = {row["paper"]["id"] for row in (archive or {}).get("papers", [])}
    families = {f["name"]: f for f in registry["families"]}
    records = []
    entry_ids = [e.get("paper", e)["id"] for kind in ("included", "corrected", "deferred", "excluded", "withdrawn")
                 for e in bundle.get(kind, [])]
    if len(entry_ids) != len(set(entry_ids)):
        raise ValueError("同一批次的论文不能同时出现在多个决定中")
    for kind in ("included", "corrected"):
        for entry in bundle.get(kind, []):
            paper = dict(entry["paper"])
            missing = [field for field in PAPER_FIELDS if paper.get(field) in (None, "")]
            if missing:
                raise ValueError(f"{paper.get('id')} 缺少论文字段：{', '.join(missing)}")
            check_review(entry.get("qualityReview"), paper["id"])
            revising_release = kind == "corrected" and entry.get("familyRelease")
            if entry.get("familyRelease"):
                check_family_release(entry)
                previous = papers.get(paper["id"])
                if revising_release and previous and is_briefing_paper(previous):
                    raise ValueError(f"{paper['id']} 不能用模型家族动态覆盖已有论文")
            if kind == "included" or entry.get("familyRelease"):
                check_increment(entry, retained_ids, restoring=kind == "included" and paper["id"] in archived_ids,
                                revising_release=revising_release)
                if is_briefing_paper(paper):
                    check_reading_value(entry)
            if not 0 < len((entry.get("brief") or "").strip()) <= 80:
                raise ValueError(f"{paper['id']} 需要 brief：一句话（不超过 80 字）说明它是什么；更正写明改了什么")
            if kind == "included" and paper["id"] in papers:
                raise ValueError(f"{paper['id']} 已在目录中；请放入 corrected")
            if kind == "corrected":
                if paper["id"] not in papers:
                    raise ValueError(f"{paper['id']} 不在目录中，无法更正")
                paper["addedAt"] = papers[paper["id"]].get("addedAt")
            paper = {k: v for k, v in paper.items() if v is not None or k in ("pdf", "code")}
            papers[paper["id"]] = paper
            reason = entry.get("reason") or ("阅读相关方法与实验正文后收录；概览保留贡献、证据及使用限制。" if kind == "included"
                                             else "核对正文后更正方法或实验相关内容。")
            records.append(decision(entry, "included" if kind == "included" else "existing", date, reason))
            name = entry.get("family")
            if name:
                family = families.setdefault(name, {"name": name, "paperIds": [], "sources": []})
                if family not in registry["families"]:
                    registry["families"].append(family)
                family["paperIds"] = list(dict.fromkeys(family["paperIds"] + [paper["id"]]))
                family["sources"] = list(dict.fromkeys(family["sources"] + [paper["url"]]))
    for kind in ("deferred", "excluded"):
        for entry in bundle.get(kind, []):
            if entry["id"] in papers:
                raise ValueError(f"{entry['id']} 仍在公开目录；撤下请用 withdrawn 并保留恢复条件")
            records.append(decision(entry, kind, date, entry.get("reason")))
    for entry in bundle.get("withdrawn", []):
        paper_id = entry["id"]
        if archive is None or paper_id not in papers:
            raise ValueError(f"{paper_id} 撤下须提供归档且论文仍在公开目录")
        kind = entry.get("decision")
        if kind not in {"deferred", "excluded"} or not str(entry.get("restoreWhen") or "").strip():
            raise ValueError(f"{paper_id} 撤下须说明 deferred/excluded 和 restoreWhen")
        check_value(entry.get("valueAssessment"), paper_id, "defer" if kind == "deferred" else "exclude")
        review = entry.get("qualityReview") or {}
        if not review.get("sources") or not review.get("readScope"):
            raise ValueError(f"{paper_id} 撤下须保留实际审核来源和范围")
        paper = papers.pop(paper_id)
        records.append(decision({**entry, "paper": paper}, kind, date, entry.get("reason")))
        old = next((x for x in archive["papers"] if x["paper"]["id"] == paper_id), None)
        history = (old or {}).get("collectionHistory", []) + [
            {"date": day["date"], "kind": event} for day in catalogue.get("collectionUpdates", [])
            for event in ("added", "updated") if paper_id in day[event]]
        history = [dict(date=d, kind=k) for d, k in sorted({(h["date"], h["kind"]) for h in history})]
        archived = {"paper": copy.deepcopy(paper), "withheldAt": date, "reason": entry["reason"],
                    "restoreWhen": entry["restoreWhen"], "collectionHistory": history,
                    "qualityReview": copy.deepcopy(review), "valueAssessment": copy.deepcopy(entry["valueAssessment"])}
        if old:
            archived["previousWithdrawals"] = old.get("previousWithdrawals", []) + [
                {k: v for k, v in old.items() if k not in {"paper", "collectionHistory", "previousWithdrawals"}}]
        archive["papers"] = [x for x in archive["papers"] if x["paper"]["id"] != paper_id] + [archived]
        archive["updatedAt"] = date
    if bundle.get("withdrawn"):
        catalogue["collectionUpdates"] = [
            {"date": day["date"], **{kind: [i for i in day[kind] if i in papers] for kind in ("added", "updated")}}
            for day in catalogue.get("collectionUpdates", [])]
        catalogue["collectionUpdates"] = [day for day in catalogue["collectionUpdates"] if day["added"] or day["updated"]]
        catalogue["updatedAt"] = max(catalogue.get("updatedAt", date), date)
    order = [p["id"] for p in catalogue["papers"]]
    catalogue["papers"] = [papers[i] for i in order if i in papers] + [p for i, p in papers.items() if i not in order]
    # A later withdrawal must not erase the original inclusion decision on the same day.
    seen = {(r["id"], r["reviewedAt"], r["decision"]) for r in records}
    decisions[:] = [d for d in decisions if (d["id"], d.get("reviewedAt"), d.get("decision")) not in seen] + records
    return records


def display_name(paper):
    """Short label for the briefing: the first short alias (model name) when there is one."""
    alias = next((a for a in paper.get("aliases") or [] if len(a) <= 32), None)
    return alias or paper["title"]


def is_briefing_paper(paper):
    if paper["status"] != "report":
        return paper["status"] in {"preprint", "workshop", "published"}
    venue = paper["venue"].casefold()
    if any(label in venue for label in ("模型说明", "模型卡", "项目文档", "架构说明", "官方文档", "模型权重", "榜单", "版本说明", "发布说明",
                                        "model card", "model weights", "leaderboard", "readme", "release notes")):
        return False
    # A research report can be published in HTML without a separate PDF.
    return bool(paper.get("pdf") or "技术报告" in venue or "technical report" in venue)


def day_additions(catalogue, day):
    """Include papers recorded by a separate update on the same Beijing date."""
    recorded = {key for update in catalogue.get("collectionUpdates", []) if update["date"] == day
                for key in update["added"]}
    return {p["id"]: p for p in catalogue["papers"]
            if (p.get("addedAt") == day or p["id"] in recorded) and is_briefing_paper(p)}


def day_family_releases(root, catalogue, day):
    """Use approved release decisions, never a name match or a repository modification date."""
    path = root / "research/decisions.json"
    if not path.exists():
        return {}
    selected = {row["id"]: row for row in json.loads(path.read_text())
                if row.get("reviewedAt") == day and row.get("decision") in ("included", "existing")
                and row.get("familyRelease") is True}
    if not selected:
        return {}
    registry = json.loads((root / "research/model-families.json").read_text())
    families = {f["name"]: f for f in registry["families"]}
    releases = {}
    for paper in catalogue["papers"]:
        key = paper["id"]
        row = selected.get(key)
        if not row or is_briefing_paper(paper):
            continue  # A subsequent paper takes precedence over its model card.
        family = families.get(row["family"], {})
        if key not in family.get("paperIds", []) or row["url"] != paper["url"] or row["url"] not in family.get("sources", []):
            raise ValueError(f"{key} 模型家族、版本或官方发布链接与登记表不符")
        entry = {**row, "paper": paper}
        check_family_release(entry)
        releases[key] = entry
    return releases


def direction_digest(bundle, catalogue, site, overview, recent=None):
    """Group additions by their catalogue direction and keep bibliographic corrections together."""
    topics = defaultdict(list)
    for kind in ("included", "corrected"):
        for entry in bundle.get(kind, []):
            p = entry["paper"]
            topics[p["category"], p["section"], p["topicId"]].append((kind, entry))

    directions, corrections = [], []
    for category in catalogue["categories"]:
        additions = []
        for section in category["children"]:
            for topic in section["children"]:
                rows = topics.pop((category["id"], section["id"], topic["id"]), [])
                for kind, entry in sorted(rows, key=lambda row: row[1]["paper"]["date"], reverse=True):
                    p = entry["paper"]
                    link = f"[{entry.get('name') or display_name(p)}]({p['url']})"
                    if kind == "corrected":
                        corrections.append(f"- {link} {entry['brief']}")
                    else:
                        venue = "" if p["status"] == "preprint" or p["venue"] in entry["brief"] else f" · {p['venue']}"
                        first_date = f"（{p['date'][:7]} 首发）" if recent and p["date"] < recent else ""
                        reading_note = " ".join(filter(None, [entry["brief"], entry.get("readingValue")]))
                        additions.append(f"- **{topic['name']}**　{reading_note} {link}{venue}{first_date}")
        if additions:
            heading = f"### [{category['name']}]({site}?category={category['id']}&sort=added)"
            directions.extend([heading, "", *additions, ""])
    if topics:
        raise ValueError(f"小报论文的主路径与站内目录不符：{list(topics)}")

    lines = []
    if directions:
        lines.extend(["## 按方向浏览", "", overview, "", *directions])
    if corrections:
        lines.extend(["## 论文更正", ""])
        if not directions:
            lines.extend([overview, ""])
        lines.extend(corrections)
    if bundle.get("releases"):
        if corrections:
            lines.append("")
        lines.extend(["## 模型家族动态", ""])
        for entry in bundle["releases"]:
            lines.append(f"- **{entry['family']}**　{entry['brief']} {entry['readingValue']} [官方发布]({entry['paper']['url']})")
    return "\n".join(lines).rstrip()


def preview_inclusions(entries):
    """Let the reviewer compare claims and decisions. Validation cannot establish novelty."""
    for entry in entries:
        paper, value = entry["paper"], entry["valueAssessment"]
        comparator = value.get("closestId") or value["coverageGap"]
        print(f"\n{paper['title']}（{paper['id']}）")
        print(f"  原有判断（{comparator}） {value['priorJudgment']}")
        print(f"  独立贡献  {value['comparison']}")
        print(f"  原文发现  {entry['qualityReview']['claim']}")
        print(f"  关键依据  {entry['qualityReview']['evidence']}")
        print(f"  最强反证与适用范围  {value['countercheck']}")
        print(f"  对研究判断的影响  {value['reason']}")
    if entries:
        print("\n若缺少独立贡献，或拿掉这篇也不影响研究判断，请改为 deferred 后重新预检。")


def main():
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("input", type=Path)
    cli.add_argument("--dry-run", action="store_true", help="预览每篇候选的新增证据和研究价值，不写入文件")
    args = cli.parse_args()
    paths = {name: ROOT / path for name, path in [("catalogue", "data/papers.json"), ("decisions", "research/decisions.json"),
                                                  ("registry", "research/model-families.json"),
                                                  ("archive", "research/withheld-papers.json")]}
    original = {name: json.loads(path.read_text()) for name, path in paths.items()}
    data = copy.deepcopy(original)
    bundle = json.loads(args.input.read_text())
    try:
        records = apply(bundle, data["catalogue"], data["decisions"], data["registry"], data["archive"])
    except (KeyError, ValueError) as error:
        print(f"未写入任何文件：{error}", file=sys.stderr)
        return 1
    changed = [name for name in paths if data[name] != original[name]]
    if args.dry_run:
        preview_inclusions(bundle.get("included", []) + [e for e in bundle.get("corrected", []) if e.get("familyRelease")])
    else:
        for name in changed:
            paths[name].write_text(json.dumps(data[name], ensure_ascii=False, indent=2) + "\n")
    counts = {k: len(bundle.get(k, [])) for k in ("included", "corrected", "deferred", "excluded", "withdrawn")}
    status = "格式预检通过" if args.dry_run else ("已写入" if changed else "无变化")
    print(f"{status} {counts}，决定记录 {len(records)} 条。")
    if "catalogue" not in changed:
        print("本批公开目录无变化，无需记录上新。")
    elif not args.dry_run:
        print("请运行 npm run record:updates && npm run check")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Persistent, ranked review queue across runs. Ranking orders work; it never drops candidates.

  python3 scripts/review_queue.py add REPORT [REPORT ...]   merge collector / Consensus reports
  python3 scripts/review_queue.py top [-n 40]              list open items, highest priority first
  python3 scripts/review_queue.py packet [--follow-up] --output FILE
  python3 scripts/review_queue.py screen ID --verdict not-relevant|needs-fulltext --reason TEXT

Screening is an abstract-level triage note kept in work/ (not a public decision). A later
revision of the candidate reopens it, like deferred decisions in research/decisions.json.
"""
import argparse
import hashlib
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from collect import ROOT, apply_decisions, family_queries, keys, merge_candidates  # noqa: E402

QUEUE = ROOT / "work/collection/queue.json"
SCREENING = ROOT / "work/collection/screening.json"
VERDICTS = {"not-relevant", "needs-fulltext"}

# Work-order hints only. Match a subject and a research question together. Overlapping
# questions, repeated keywords and extra discovery routes never increase this priority.
QUESTIONS = [
    (re.compile(subject, re.I), re.compile(question, re.I)) for subject, question in [
        (r"\b(?:tabular (?:foundation|models?|prediction|learning|benchmarks?|in.context|classification|"
         r"regression|machine learning|data|imputation)|tab[ -]?arena|tabpfn\w*|tabicl\w*|limix|"
         r"prior.data.fitted|(?:relational|table).foundation|relational (?:data\w*|learning))\b",
         r"\b(?:benchmark\w*|model selection|generali[zs]\w*|distribution shift|robustness|leakage|"
         r"adaptation|distill\w*|calibration|extrapolat\w*|feature (?:engineering|selection|generation)|"
         r"compar\w*|(?:cross|multi).(?:domain|dataset|task)|out.of.distribution|ablations?|fine.tun\w*)\b"),
        (r"\b(?:(?:schema|entity).(?:matching|linking|resolution)|relational (?:data\w*|learning)|"
         r"multi.table|joinable tables?|(?:automated|automatic).feature.engineering|feature (?:search|construction))\b",
         r"\b(?:candidates?|ranking|retriev\w*|label\w*|cost\w*|baseline\w*|cross.table|context\w*|downstream|compar\w*)\b"),
        (r"\b(?:tabular|tabpfn\w*|tabicl\w*|(?:fin)?jev|decision.models?|decision.focused|decision.foundation|predict.then.optimi\w*|"
         r"treatment effects?|causal (?:inference|discovery|representation)|counterfactual (?:prediction|estimation)|"
         r"policy (?:learning|evaluation))\b",
         r"\b(?:cost.sensitive|regret|intervention\w*|policy (?:value|learning|evaluation)|decision.quality|risk scoring|prompt optim\w*|"
         r"counterfactual\w*|confound\w*|off.policy|uplift)\b"),
        (r"\b(?:tabular|in.context learning|kv.cache|prefix cach\w*|context cach\w*)\b",
         r"\A(?=[\s\S]*\b(?:reuse|repeated|prefix sharing|batch size|shared prefix|context length|"
         r"in.context learning|prefill)\b)[\s\S]*\b(?:latency|throughput|memory footprint|peak memory)\b"),
    ]
]
SUPPLEMENT = re.compile(r"^\s*(?:(?:fig(?:ure)?\.?|table)\s*\d+\b|(?:supplementary (?:files?|data)|"
                        r"results archive|replication (?:data|package)|code (?:for|and data for))\b)", re.I)
ARCHIVE = re.compile(r"^\s*(?:the |this )?(?:archive|repository|dataset|data set|package) "
                     r"(?:contains|covers|includes|provides|accompanies)\b", re.I)
FINITE_STATE = re.compile(r"\btabular (?:reinforcement learning|RL|MDPs?|Q.learning)\b", re.I)
DIRECT = re.compile(r"\b(?:tabpfn\w*|tabicl\w*|limix|(?:fin)?jev|tab[ -]?arena|prior.data.fitted|"
                    r"(?:tabular|relational|table) foundation|decision models?)\b", re.I)
GENERATION = re.compile(r"\b(?:decoding|video understanding|tool calling|autoregressive|agentic)\b", re.I)
CACHE = re.compile(r"\b(?:kv.cache|prefix cach\w*|context cach\w*)\b", re.I)
REUSE = re.compile(r"\b(?:shared (?:context|prefix)|multi.query|prefix (?:reuse|sharing)|repeated queries)\b", re.I)
COMPARABLE = re.compile(r"\b(?:external validation|independent cohort|cross.(?:dataset|cohort|site)|"
                        r"time.based split|held.out (?:sites?|hospitals?)|matched budget|ablations?|"
                        r"out.of.time|negative transfer|data leakage|distribution shift|tab[ -]?arena)\b", re.I)


def today():
    return datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()


def read(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def relevance_pattern():
    config = json.loads((ROOT / "research/sources.json").read_text())
    _, names = family_queries(json.loads((ROOT / "research/model-families.json").read_text())["families"])
    return re.compile(config["relevancePattern"] + "|" + "|".join(r"\b" + re.escape(n) + r"\b" for n in names), re.I)


def score(item, pattern):
    """Order reading only. Refresh breaks ties by source date, never by discovery counts."""
    title, abstract = item.get("title") or "", item.get("abstract") or ""
    if SUPPLEMENT.search(title) or (ARCHIVE.search(abstract) and re.search(
            r"(?:zenodo\.|figshare\.|dataverse\.)", item.get("url") or "", re.I)):
        return -1  # keep the lead for locating its parent paper
    direct = DIRECT.search(title)
    if FINITE_STATE.search(title) and not direct:
        return 0  # "tabular" can mean a finite state-action lookup table
    content = title + "\n" + abstract
    if direct and COMPARABLE.search(content):
        return 6
    if GENERATION.search(title) and CACHE.search(title) and not direct and not REUSE.search(content):
        return 2 * bool(pattern.search(title)) + bool(pattern.search(abstract))
    if any(subject.search(title) and question.search(content) for subject, question in QUESTIONS):
        if direct:
            return 5
        return 4 if abstract else 3
    if direct:
        return 3
    return 2 * bool(pattern.search(title)) + bool(pattern.search(abstract))


def needs_update_check(item, papers):
    """Existing papers only reopen when the source shows a newer revision or a venue record."""
    paper = papers.get(item["existingIds"][0]) if item.get("existingIds") else None
    if not paper:
        return False
    newer = (item.get("updated") or "") > paper.get("updated", "")
    source_venue = str(item.get("venue") or "").strip()
    known_venue = str(paper.get("venue") or "").strip()
    # Index venue fields also contain repositories; those are not acceptance updates.
    repository = re.search(r"arxiv|biorxiv|medrxiv|chemrxiv|techrxiv|ssrn|preprint|预印本", source_venue, re.I)
    changed_venue = source_venue and source_venue.casefold() != known_venue.casefold() and not repository
    venue = paper.get("status") == "preprint" and bool(item.get("officialDecision") or changed_venue)
    return newer or venue


def refresh(items, screening):
    catalogue = json.loads((ROOT / "data/papers.json").read_text())
    papers = {p["id"]: p for p in catalogue["papers"]}
    merged = merge_candidates(items, catalogue["papers"])
    apply_decisions(merged, json.loads((ROOT / "research/decisions.json").read_text()))
    notes = {key: note for note in screening for key in keys(note)}
    pattern, result = relevance_pattern(), []
    for item in merged:
        note = next((notes[k] for k in keys(item) if k in notes), None)
        if note and (item.get("updated") or item.get("date") or "") <= note.get("sourceUpdated", ""):
            item["screen"] = note
        else:
            item.pop("screen", None)
        state = item["reviewState"]
        if state == "existing-check-update":
            item["open"] = needs_update_check(item, papers)
        else:
            item["open"] = state == "needs-review" and (item.get("screen") or {}).get("verdict") != "not-relevant"
        if not item["open"] and state != "needs-review" and not item.get("screen"):
            continue  # decided or unchanged: the next collection re-adds it if a revision appears
        item["score"] = score(item, pattern)
        result.append(item)
    result.sort(key=lambda x: x.get("date") or "", reverse=True)
    return sorted(result, key=lambda x: (not x["open"], -x["score"]))


def add(reports):
    queue = read(QUEUE, {"items": []})
    day, incoming = today(), []
    for path in reports:
        for item in json.loads(Path(path).read_text()).get("candidates", []):
            incoming.append({**item, "lastSeen": day})
    # New records first so fresher abstracts and lastSeen win; old firstSeen fills in when merged.
    items = refresh(incoming + queue["items"], read(SCREENING, []))
    for item in items:
        item.setdefault("firstSeen", day)
    write(QUEUE, {"updatedAt": day, "items": items})
    print(f"队列 {len(items)} 条，其中待处理 {sum(i['open'] for i in items)} 条。")


def top(limit):
    items = [i for i in read(QUEUE, {"items": []})["items"] if i["open"]]
    for item in items[:limit]:
        kind = "更新核对" if item.get("existingIds") else (item.get("screen") or {}).get("verdict", "待初筛")
        print(f'{item["score"]:>3}  {item.get("date") or "????":<10} {kind:<14} {item.get("id") or item.get("url")}  {item.get("title", "")[:90]}')
    print(f"共 {len(items)} 条待处理。")


def prior_questions(body, public_urls=None):
    """Pair a headline with the published finding(s) linked from its paragraphs."""
    sections = re.split(r"^## (.+)$", body, flags=re.M)
    by_name = dict(zip(sections[1::2], sections[2::2]))
    highlights = by_name.get("今日看点") or by_name.get("今天的看点", "")
    rows = by_name.get("按方向浏览", "")
    findings = {url: re.sub(r"^\*\*.+?\*\*\s*", "", note).split("。 ")[0].rstrip("。") + "。"
                for note, url in re.findall(r"^- (.+?)\s+\[[^\]\n]+\]\((https?://\S+)\)", rows, re.M)}
    questions = []
    for block in re.split(r"(?=^(?:\*\*|### ))", highlights, flags=re.M):
        match = re.match(r"\*\*(.+?)\*\*|### (.+)", block)
        if match:
            linked = {url: note for url, note in findings.items() if f"]({url})" in block}
            if public_urls is not None and (not linked or not linked.keys() <= public_urls):
                continue  # preserve the receipt, but do not reuse a withdrawn comparison
            questions.append({"headline": match[1] or match[2], "findings": list(linked.values())})
    return questions


def recent_highlights(daily, limit=5, *, public_urls=None):
    """Show prior questions for comparison, without bringing private run notes into the packet."""
    from send_briefing import with_site_link
    issues = {}
    for path in sorted(daily.glob("*/*/feishu-delivery.json"), reverse=True):
        if len(issues) >= limit:
            break
        day = path.parent.parent.name
        if day in issues:
            continue
        try:
            receipt = read(path, {})
            if not isinstance(receipt, dict) or receipt.get("status") != "verified" or receipt.get("date") != day:
                continue
            body = with_site_link((path.parent / "briefing.md").read_text().strip())
        except (OSError, ValueError):
            continue
        if hashlib.sha256(body.encode()).hexdigest() != receipt.get("bodySha256"):
            continue  # a later edit is not necessarily what readers saw
        questions = prior_questions(body, public_urls)
        if questions:
            issues[day] = questions
    return issues


def distinct_reads(items):
    """A venue DOI and preprint DOI can identify the same revision. Keep both source links."""
    result, positions = [], {}
    for item in items:
        key = (item.get("id"), item.get("title"), item.get("updated") or item.get("date"))
        if not all(key):
            result.append(item)
        elif key not in positions:
            positions[key] = len(result)
            result.append(item)
        else:
            index = positions[key]
            first, url = result[index], item.get("url")
            extra = first.get("otherUrls", [])
            if url and url != first.get("url") and url not in extra:
                result[index] = {**first, "otherUrls": [*extra, url]}
    return result


def family_release_leads(run_dir):
    """A repository may link an old paper or no paper. Surface matches separately for verification."""
    report = read(run_dir / "candidates-reports.json", {})
    leads = [{"url": r["source"], "families": r["families"], "repoModified": r["repoModified"]}
             for r in report.get("runs", []) if r.get("channel") == "reports" and r.get("status") == "complete"
             and r.get("families") and r.get("repoModified")]
    return sorted(leads, key=lambda r: r["repoModified"], reverse=True)


def review_packet(items, limit=20, backlog=5, *, follow_up=False):
    """Keep first reads, unresolved full texts and changes to existing papers separate."""
    fresh, pending, updates = [], [], []
    for item in items:
        if not item.get("open"):
            continue
        if item.get("reviewState") == "existing-check-update":
            updates.append(item)
        elif (item.get("screen") or {}).get("verdict") == "needs-fulltext":
            pending.append(item)
        else:
            fresh.append(item)
    open_total = len(fresh) + len(pending) + len(updates)
    pending = distinct_reads(pending)
    pool = pending if follow_up else distinct_reads(fresh)
    head = pool[:limit]
    older = sorted(pool[limit:], key=lambda i: (i.get("firstSeen") or "", i.get("id") or i.get("url") or ""))[:backlog]
    fields = ("id", "title", "url", "otherUrls", "date", "updated", "firstSeen", "score", "discoveredVia", "reviewState")
    changes = ("id", "existingIds", "title", "url", "updated", "venue", "officialDecision")
    return {"openTotal": open_total, "pendingFulltext": len(pending),
            "reportLeads": [{k: i[k] for k in ("id", "title", "url", "sources", "retrievalEvidence", "discoveredVia",
                                               "reviewState", "screen") if k in i}
                            for i in (pending if follow_up else fresh) if i.get("reportLead")],
            "updateTotal": len(updates), "updateChecks": [
                {k: item[k] for k in changes if item.get(k)} for item in updates[:limit + backlog]],
            "selected": len(head + older), "items": [
        {**{k: item[k] for k in fields if k in item}, "abstract": (item.get("abstract") or "")[:1600],
         "abstractTruncated": len(item.get("abstract") or "") > 1600,
         **({"restoreWhen": item["previousDecision"]["restoreWhen"]}
            if (item.get("previousDecision") or {}).get("restoreWhen") else {}),
         **({"followUpReason": item["screen"].get("reason", "")[:400]} if follow_up else {}),
         "selection": "follow-up" if follow_up else "backlog" if index >= len(head) else "ranked"}
        for index, item in enumerate(head + older)]}


def screen(identifier, verdict, reason):
    queue = read(QUEUE, {"items": []})
    item = next((i for i in queue["items"] if identifier in (i.get("id"), i.get("url"))), None)
    if not item:
        raise SystemExit(f"队列中没有 {identifier}")
    screening = [n for n in read(SCREENING, []) if not keys(n) & keys(item)]
    screening.append({"id": item.get("id"), "url": item.get("url"), "title": item.get("title"), "doi": item.get("doi"),
                      "verdict": verdict, "reason": reason, "screenedAt": today(),
                      "sourceUpdated": item.get("updated") or item.get("date") or ""})
    write(SCREENING, screening)
    queue["items"] = refresh(queue["items"], screening)
    write(QUEUE, queue)
    print(f"已记录初筛：{identifier} → {verdict}")


def screen_batch(path):
    queue = read(QUEUE, {"items": []})
    by_id = {value: i for i in queue["items"] for value in (i.get("id"), i.get("url")) if value}
    notes = read(SCREENING, [])
    for row in json.loads(path.read_text()):
        item = by_id.get(row.get("id"))
        if not item or row.get("verdict") not in VERDICTS or not row.get("reason", "").strip():
            raise ValueError("批量初筛包含未知 ID、无效结论或空理由；未写入")
        notes = [n for n in notes if not keys(n) & keys(item)]
        notes.append({**{k: item.get(k) for k in ("id", "url", "title", "doi")},
                      "verdict": row["verdict"], "reason": row["reason"], "screenedAt": today(),
                      "sourceUpdated": item.get("updated") or item.get("date") or ""})
    refreshed = refresh(queue["items"], notes)
    write(SCREENING, notes)
    write(QUEUE, {**queue, "items": refreshed})
    print("批量初筛已记录；未公开收录任何论文。")


def main():
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = cli.add_subparsers(dest="command", required=True)
    sub.add_parser("add").add_argument("reports", nargs="+")
    sub.add_parser("screen-batch").add_argument("input", type=Path)
    sub.add_parser("top").add_argument("-n", type=int, default=40)
    p = sub.add_parser("packet", help="Write a bounded abstract triage packet; never removes candidates")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--backlog", type=int, default=5)
    p.add_argument("--follow-up", action="store_true", help="Only previously screened leads awaiting full text")
    p.add_argument("--output", type=Path, required=True)
    s = sub.add_parser("screen")
    s.add_argument("identifier")
    s.add_argument("--verdict", required=True, choices=sorted(VERDICTS))
    s.add_argument("--reason", required=True)
    args = cli.parse_args()
    if args.command == "add":
        add(args.reports)
    elif args.command == "screen-batch":
        screen_batch(args.input)
    elif args.command == "top":
        top(args.n)
    elif args.command == "packet":
        if args.limit < 0 or args.backlog < 0 or args.limit + args.backlog < 1:
            cli.error("packet sizes must be nonnegative with a positive total")
        packet = review_packet(read(QUEUE, {"items": []})["items"], args.limit, args.backlog,
                               follow_up=args.follow_up)
        if not args.follow_up:
            current = read(ROOT / "data/papers.json", {})["papers"]
            packet["familyReleaseLeads"] = family_release_leads(args.output.parent)
            packet["recentHighlights"] = recent_highlights(QUEUE.parent / "daily",
                                                           public_urls={p["url"] for p in current})
        write(args.output, packet)
        kind = "待补正文" if args.follow_up else "初筛"
        if packet["reportLeads"]:
            print(f"另核对 reportLeads 中 {len(packet['reportLeads'])} 条报告线索，与排序项可能重合。")
        if packet.get("familyReleaseLeads"):
            print(f"familyReleaseLeads 有 {len(packet['familyReleaseLeads'])} 个仓库匹配家族名，需核实发布方及版本。")
        print(f"本包{kind} {packet['selected']} 条。队列中共 {packet['pendingFulltext']} 条待补正文、"
              f"{packet['updateTotal']} 条更新核对。{args.output}")
    else:
        screen(args.identifier, args.verdict, args.reason)


if __name__ == "__main__":
    main()

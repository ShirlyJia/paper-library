"""Plan and run the daily intake per channel; record the run once review and publication are done.

Each channel keeps its own checkpoint, so one failing source no longer forces every
channel back into a six-month backfill. Candidates go to the persistent review
queue (scripts/review_queue.py); retrieval checkpoints never certify review or publication.
"""
import argparse
import calendar
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
STATE_PATH = ROOT / "work/collection/daily-state.json"
TIMEZONE = ZoneInfo("Asia/Shanghai")
# cadence in days; "incremental" re-reads the last 7 days (plus 3 days of overlap since the
# checkpoint), "six-months" re-reads half a year because index dates lag publication dates.
CHANNELS = {
    "arxiv": (1, "incremental"),
    "fulltext": (1, "incremental"),
    "reports": (1, "incremental"),
    "semantic": (7, "six-months"),
    "citations": (7, "six-months"),
    "formal": (7, "six-months"),
    "references": (7, "incremental"),
    "web": (7, "incremental"),
    # Run by the reviewer, not collect.py: ranked connector results and official family pages change slowly.
    "consensus": (7, "six-months"),
    "families": (7, "six-months"),
}
MANUAL = {
    "web": "按 research/web-sources.json 用网页检索工具逐项补查，保存 web-report.json（检索记录、证据链接及候选），运行 npm run queue -- add 本次目录/web-report.json；不能因其他接口失败而跳过。",
    "consensus": "按 research/connector-sources.json 执行 Consensus search/fetch，导出 本次目录/consensus.json 后运行 "
                 "npm run collect:consensus -- --input 本次目录/consensus.json --output 本次目录/consensus-candidates.json "
                 "&& npm run queue -- add 本次目录/consensus-candidates.json",
    "families": "npm run fetch:sources -- --families --out 本次目录/families，逐项核对版本动态",
}
WEB_CONFIG = ROOT / "research/web-sources.json"
SITE = "https://shirlyjia.github.io/paper-library/"
REVIEW_KEYS = {"schemaVersion", "date", "runDirectory", "baseCommit", "plan", "channels", "decisions",
               "qualityReviewedIds", "queue", "briefing", "publication", "checkpoint", "notes"}


def six_months_before(today):
    month_index = today.year * 12 + today.month - 1 - 6
    year, month = divmod(month_index, 12)
    month += 1
    return date(year, month, min(today.day, calendar.monthrange(year, month)[1]))


def read_state(state):
    channels = {}
    for name, value in (state.get("channels") or {}).items():
        if name not in CHANNELS:
            raise ValueError(f"未知检索渠道：{name}")
        channels[name] = date.fromisoformat(value)
    return channels


def plan_window(today, state, only=None):
    checkpoints = read_state(state)
    groups, skipped = {}, []
    for name, (cadence, window) in CHANNELS.items():
        if only and name not in only:
            continue
        last = checkpoints.get(name)
        if last and last > today:
            raise ValueError(f"{name} 检查点晚于今天，请核对")
        cooldown = state.get("cooldowns", {}).get(name)
        if cooldown and today < date.fromisoformat(cooldown["retryAfter"]):
            skipped.append({"channel": name, "status": "cooldown", "nextDue": cooldown["retryAfter"], "reason": cooldown["reason"]})
            continue
        if last and (today - last).days < cadence:
            skipped.append({"channel": name, "lastCompleted": last.isoformat(), "nextDue": (last + timedelta(days=cadence)).isoformat()})
            continue
        if not last:
            since = six_months_before(today)
        elif name in ("fulltext", "reports") and (today - date.fromisoformat(state.get("backfills", {}).get(name, last.isoformat()))).days >= 7:
            since = min(six_months_before(today), last - timedelta(days=3))
        elif window == "incremental":
            since = min(today - timedelta(days=7), last - timedelta(days=3))
        else:
            # Catch up a long interruption even if it started outside six months.
            since = min(six_months_before(today), last - timedelta(days=3))
        groups.setdefault(since, []).append(name)
    return {
        "requireReadingValue": True, "requireHighlightReason": True, "timezone": "Asia/Shanghai",
        "until": today.isoformat(),
        "groups": [{"since": since.isoformat(), "channels": names} for since, names in sorted(groups.items())],
        "manual": [{"channel": name, "todo": MANUAL[name]} for names in groups.values() for name in names if name in MANUAL],
        "skipped": skipped,
        "previousCheckpoint": state,
        "backfillChannels": [name for since, names in groups.items() for name in names
                             if name in ("fulltext", "reports") and since <= six_months_before(today)],
    }


def channel_status(plan, reports):
    """A channel counts as complete only when every one of its runs in this run directory completed."""
    planned = {name for group in plan["groups"] for name in group["channels"]}
    runs = [run for report in reports for run in report.get("runs", [])]
    result = {}
    for name in sorted(planned):
        own = [run for run in runs if run.get("channel") == name]
        failures = [{k: run.get(k) for k in ("source", "status", "error") if run.get(k)} for run in own if run.get("status") != "complete"]
        if name == "reports":
            since = next(group["since"] for group in plan["groups"] if name in group["channels"])
            windows = [r for r in reports if any(u.get("source") == "hub-window" for u in r.get("runs", []))]
            summary = next((r for r in own if r.get("source") == "hub-window"), None)
            if not summary or not any(r.get("pages") for r in own):
                failures.append({"source": "hub-window", "status": "incomplete", "error": "缺少模型列表检索或完成记录"})
            elif name in plan.get("backfillChannels", []) and not summary.get("backfill"):
                failures.append({"source": "hub-window", "status": "incomplete", "error": "半年回查未完成"})
            elif not any(r.get("since") == since and r.get("until") == plan["until"] for r in windows):
                failures.append({"source": "hub-window", "status": "incomplete", "error": "报告窗口与本次计划不符"})
        result[name] = {"status": "complete" if own and not failures else "incomplete", "runs": len(own), "failures": failures}
        if name == "families":
            result[name]["scopeCounts"] = {scope: sum(r.get("scope", "unknown") == scope for r in own)
                                           for scope in ("release-page", "known-paper-only", "unknown")}
    for item in plan.get("skipped", []):
        result[item["channel"]] = {"status": item.get("status", "not-due"), "nextDue": item["nextDue"]}
    return result


def web_report_errors(report):
    """A daily web sweep is finite coverage, never a claim of exhaustive search."""
    expected = {lane["id"] for lane in json.loads(WEB_CONFIG.read_text())["lanes"]}
    runs = report.get("runs", [])
    errors = []
    for lane in sorted(expected):
        own = [r for r in runs if r.get("source") == lane and r.get("channel") == "web"]
        if not own or any(r.get("status") != "complete" or not r.get("query")
                          or not r.get("evidence") or not r.get("note") for r in own):
            errors.append(lane)
    return errors


def pending_fulltext(plan, run_dir):
    """Keep the original query window when continuing an unfinished weekly sweep."""
    if "fulltext" not in plan.get("backfillChannels", []):
        return None
    previous = plan.get("previousCheckpoint", {})
    completed = previous.get("backfills", {}).get("fulltext", "")
    since = next(g["since"] for g in plan["groups"] if "fulltext" in g["channels"])
    for path in sorted((ROOT / "work/collection/daily").glob("*/*/candidates-fulltext.json"), reverse=True):
        if path.parent == run_dir:
            continue
        try:
            report = json.loads(path.read_text())
            if not (report["since"] <= since and completed < report["until"] <= plan["until"]):
                continue
            if report.get("channels") == ["fulltext"] and any(r.get("nextCursor") for r in report.get("runs", [])):
                return path, report["until"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def run_automatic(plan, run_dir):
    """Isolate process crashes and queue failures as well as HTTP failures."""
    status = 0
    outputs = []
    resumed = pending_fulltext(plan, run_dir)
    jobs = []
    for group in plan["groups"]:
        for name in group["channels"]:
            if name in MANUAL:
                continue
            output = run_dir / f"candidates-{name}.json"
            since = group["since"]
            if name == "fulltext" and resumed:
                # New arrivals must still be fetched while the old cursors retain their date filter.
                last = plan["previousCheckpoint"].get("channels", {}).get(name, resumed[1])
                since = min(date.fromisoformat(plan["until"]) - timedelta(days=7),
                            date.fromisoformat(min(last, resumed[1])) - timedelta(days=3)).isoformat()
                output = run_dir / "candidates-fulltext-incremental.json"
            jobs.append((name, output, ["--since", since, "--until", plan["until"]]))
    if resumed:
        print(f"OpenAlex 半年回查续接 {resumed[0].relative_to(ROOT)}；当天增量独立执行。", flush=True)
        jobs.append(("fulltext", run_dir / "candidates-fulltext.json", ["--resume", str(resumed[0])]))
    for name, output, window in jobs:
        try:
            result = subprocess.run([sys.executable, str(ROOT / "scripts/collect.py"), *window,
                                     "--channels", name, "--output", str(output)], cwd=ROOT)
            status = status or result.returncode
            if not output.exists():
                raise RuntimeError(f"Collector exited {result.returncode} without a report")
            outputs.append((name, output))
        except (OSError, RuntimeError) as error:
            status = status or 2
            output.with_name(output.stem + "-error.json").write_text(json.dumps({"runs": [
                {"channel": name, "source": "runner", "status": "failed", "error": str(error)}], "candidates": []}, indent=2))
            print(f"{name} 未完成：{error}；继续其他渠道。", file=sys.stderr)
    if outputs:
        try:
            queued = subprocess.run([sys.executable, str(ROOT / "scripts/review_queue.py"), "add",
                                     *[str(p) for _, p in outputs]], cwd=ROOT)
            if queued.returncode:
                raise RuntimeError(f"Queue import exited {queued.returncode}; candidates retained")
        except (OSError, RuntimeError) as error:
            status = status or 2
            for name, _ in outputs:
                (run_dir / f"candidates-{name}-error.json").write_text(json.dumps({"runs": [
                    {"channel": name, "source": "queue", "status": "failed", "error": str(error)}], "candidates": []}))
            print(f"队列批量导入失败：{error}", file=sys.stderr)
    return status


def validate_review(review):
    missing, extra = REVIEW_KEYS - review.keys(), review.keys() - REVIEW_KEYS
    if missing or extra:
        raise ValueError(f"review.json 字段不符：缺少 {sorted(missing)}，多出 {sorted(extra)}")
    if review["schemaVersion"] != 2:
        raise ValueError("review.json schemaVersion 必须为 2")
    for key in ("included", "corrected", "deferred", "excluded"):
        if not isinstance(review["decisions"].get(key), list):
            raise ValueError(f"decisions.{key} 必须是论文 ID 列表")
    if not set(review["qualityReviewedIds"]) <= set(review["decisions"]["included"] + review["decisions"]["corrected"]):
        raise ValueError("qualityReviewedIds 只能来自本次新增或更正")
    if set(review["checkpoint"]["advanced"]) - {n for n, c in review["channels"].items() if c["status"] == "complete"}:
        raise ValueError("只能推进本次完整完成的渠道")
    return review


CHANNEL_NAMES = {"arxiv": "arXiv", "fulltext": "OpenAlex 全文", "reports": "模型技术报告", "semantic": "语义近邻", "citations": "引用网络",
                 "formal": "正式会议", "references": "参考文献", "consensus": "Consensus", "families": "模型家族", "web": "每日网页补查"}


def briefing_entries(applied):
    """Count only publications as papers. A family tag alone never promotes a model card."""
    from apply_review import check_family_release, is_briefing_paper
    result = {"included": [], "corrected": []}
    for kind in ("included", "corrected"):
        for entry in applied.get(kind, []):
            if is_briefing_paper(entry["paper"]):
                result[kind].append(entry)
            elif entry.get("familyRelease"):
                check_family_release(entry)
                result.setdefault("releases", []).append(entry)
    return result


def classify_restorations(applied, catalogue, day):
    """An archived paper keeps its original addedAt. Report the change, not a second debut."""
    dates = {p["id"]: p.get("addedAt") for p in catalogue["papers"]}
    fresh, changes = [], list(applied.get("corrected", []))
    for entry in applied.get("included", []):
        added = dates.get(entry["paper"]["id"])
        if added and added < day:
            changes.append({**entry, "brief": "恢复收录。" + entry["brief"]})
        else:
            fresh.append(entry)
    return {**applied, "included": fresh, "corrected": changes}


def complete_day_entries(papers, catalogue, day, day_dir):
    """Use approved entries from other runs; a manual addition has its public catalogue summary."""
    from apply_review import day_additions, day_family_releases
    additions = day_additions(catalogue, day)
    releases = day_family_releases(ROOT, catalogue, day)
    if any(e["paper"]["id"] not in releases for e in papers.get("releases", [])):
        raise ValueError("模型家族动态缺少当日已写入的审核记录或公开版本")
    if not any(papers.values()) and (additions or releases):
        receipts = (json.loads(path.read_text()) for path in day_dir.glob("*/feishu-delivery.json"))
        delivered = {key for receipt in receipts if receipt.get("date") == day and receipt.get("status") == "verified"
                     for key in receipt.get("paperIds", []) + receipt.get("familyReleaseIds", [])}
        if (additions.keys() | releases.keys()) <= delivered:
            return papers
    if releases:
        papers = {**papers, "releases": list(releases.values())}
    current = {entry["paper"]["id"] for entry in papers["included"]}
    missing = additions.keys() - current
    if not missing:
        return papers
    decisions = json.loads((ROOT / "research/decisions.json").read_text())
    previous = {row["id"]: {k: row[k] for k in ("brief", "readingValue") if k in row} for row in decisions
                if row["id"] in missing and row.get("decision") == "included" and row.get("readingValue")}
    for path in sorted(day_dir.glob("*/review-input.json")):
        for entry in json.loads(path.read_text()).get("included", []):
            key = entry["paper"]["id"]
            if key in missing:
                previous[key] = {**previous.get(key, {}), **entry}
    included = list(papers["included"])
    for key, paper in additions.items():
        if key in missing:
            row = previous.get(key, {})
            brief = row.get("brief") or re.split(r"(?<=[。！？])", paper["summary"], maxsplit=1)[0]
            included.append({**row, "paper": paper, "brief": brief})
    return {**papers, "included": included, "corrected": [entry for entry in papers["corrected"]
                                                         if entry["paper"]["id"] not in additions]}


def check_highlight_blocks(text, entries, links):
    """Each question must stand on linked evidence. Keep the editor's rationale private."""
    if not re.match(r"^## (?:今日看点|今天的看点)\s*$", text, re.M) or re.search(r"\n## ", text):
        raise ValueError("看点文件只写一个今日看点栏目")
    intro, *blocks = re.split(r"(?=^(?:\*\*|### ))", text, flags=re.M)
    if not blocks or "](" in intro:
        raise ValueError("每项看点用加粗题眼或三级标题开头，原文放在对应看点中")
    by_url = {e["paper"]["url"]: e for e in entries}
    seen, headlines = set(), set()
    for block in blocks:
        title = re.match(r"\*\*([^\n]+?)\*\*|### ([^\n]+)", block)
        if not title or not (question := (title[1] or title[2]).strip()) or question in headlines:
            raise ValueError("看点标题须完整且各自回答独立问题")
        headlines.add(question)
        urls = {url for _, url in links.findall(block)}
        if not urls:
            raise ValueError(f"看点缺少本期论文链接：{question}")
        if urls & seen:
            raise ValueError("同一篇论文请合并在一个看点中展开")
        seen.update(urls)
        for url in urls:
            entry = by_url[url]
            reason = entry.get("whyNow")
            if (not isinstance(reason, str) or not reason.strip()
                    or reason.strip() in (entry.get("brief"), entry.get("readingValue"), question)):
                raise ValueError(f"{entry['paper']['id']} 缺少独立的 whyNow，说明相对近期结论为什么值得展开")


def read_highlights(path, entries, *, require_reason=False):
    if not path.is_file():
        raise ValueError("请先写 briefing-highlights.md，并将重点论文名称链接到原文")
    text = path.read_text().strip()
    names = {e["paper"]["url"]: {e["paper"]["title"], e.get("name"), *(e["paper"].get("aliases") or [])}
             for e in entries}
    # Match the exact catalogue URL, including parentheses in a publisher DOI.
    links = re.compile(r"\[([^\]\n]+)\]\((" + "|".join(re.escape(url) for url in names) + r")\)")
    if not links.search(text):
        raise ValueError("今天的看点缺少本期论文原文链接")
    if require_reason:
        check_highlight_blocks(text, entries, links)
    for paragraph in text.split("\n\n"):
        linked = set()
        for label, url in links.findall(paragraph):
            if label not in names[url]:
                raise ValueError(f"看点链接的名称与论文原文不符：{label}")
            linked.add(url)
        prose = links.sub("", paragraph)
        if "](" in prose:
            raise ValueError("今天的看点含有与本期论文原文不匹配的链接")
        for entry in entries:
            paper = entry["paper"]
            name = entry.get("name") or next(iter(paper.get("aliases") or []), paper["title"])
            if paper["url"] not in linked and re.search(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])", prose, re.ASCII):
                raise ValueError(f"今天的看点中 {name} 缺少对应论文原文链接")
    return text


def write_briefing(run_dir, plan, applied, *, papers=None):
    """Render a complete paper index and a separate section for material family releases."""
    papers = briefing_entries(applied) if papers is None else papers
    included, corrected = papers["included"], papers["corrected"]
    if not included and not corrected and not papers.get("releases"):
        return None
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from apply_review import check_reading_value, direction_digest
    if plan.get("requireReadingValue"):
        for entry in included:
            check_reading_value(entry)
    catalogue = json.loads((ROOT / "data/papers.json").read_text())
    recent = (date.fromisoformat(plan["until"]) - timedelta(days=30)).isoformat()
    changes = []
    if included:
        total = len(included)
        older = sum(e["paper"]["date"] < recent for e in included)
        if older == total:
            changes.append(f"补录 {total} 篇论文")
        else:
            detail = f"（含补录 {older} 篇）" if older else ""
            changes.append(f"新收 {total} 篇论文{detail}")
    if corrected:
        changes.append(f"更正 {len(corrected)} 篇")
    overview = f"本期{'，'.join(changes)}。"
    parts = [f"# 结构化数据研究小报｜{plan['until']}"]
    highlights = run_dir / "briefing-highlights.md"
    if included and highlights.is_file() and highlights.read_text().strip():
        parts.append(read_highlights(highlights, included, require_reason=plan.get("requireHighlightReason", False)))
    parts.append(direction_digest(papers, catalogue, SITE, overview, recent=recent))
    path = run_dir / "briefing.md"
    path.write_text("\n\n".join(parts) + "\n")
    return path


def write_run_notes(run_dir, plan, channels, applied, queue, published, notes):
    """过程记录：需要你知道或处理的问题。与小报分开输出。"""
    failed = [f"- {CHANNEL_NAMES.get(n, n)}：{len(info['failures'])} 项未完成（{next(iter(sorted({(f.get('error') or f['status'])[:60] for f in info['failures']})), '未提交执行记录')}），保留缺口"
              for n, info in channels.items() if info["status"] == "incomplete"]
    failed += [f"- {CHANNEL_NAMES.get(n, n)}：冷却至 {info['nextDue']}，其他渠道继续" for n, info in channels.items() if info["status"] == "cooldown"]
    done = [CHANNEL_NAMES.get(n, n) for n, info in channels.items() if info["status"] == "complete"]
    open_items = [i for i in queue["items"] if i.get("open")]
    changed = applied.get("included") or applied.get("corrected")
    parts = [f"# 运行记录｜{plan['until']}", "",
             "## 需要处理", "",
             *(failed or ["- 无检索失败"]),
             *([] if published or not changed else ["- 本次修改尚未上线或线上核对未完成"]),
             *[f"- {note}" for note in notes], "",
             "## 暂缓", "",
             *([f"- [{d['title']}]({d['url']})：{d['reason']}" for d in applied.get("deferred", [])] or ["- 无"]), "",
             "## 状态", "",
             f"- 已完成渠道：{'、'.join(done) or '无'}",
             f"- 待审队列：{len(open_items)} 条，其中待核对更新 {sum(i.get('reviewState') == 'existing-check-update' for i in open_items)} 条",
             f"- 发布：{'已上线并核对' if published else ('未上线' if changed else '本次无内容变化')}", ""]
    path = run_dir / "run-notes.md"
    path.write_text("\n".join(parts))
    return path


def finish(run_dir, review_input, published, notes):
    plan = json.loads((run_dir / "plan.json").read_text())
    reports = [json.loads(p.read_text()) for p in sorted(run_dir.glob("candidates*.json"))]
    for extra in ("consensus-candidates.json", "families-report.json", "web-report.json"):
        if (run_dir / extra).exists():
            reports.append(json.loads((run_dir / extra).read_text()))
    channels = channel_status(plan, reports)
    if "web" in {name for group in plan["groups"] for name in group["channels"]}:
        web_path = run_dir / "web-report.json"
        missing = web_report_errors(json.loads(web_path.read_text())) if web_path.exists() else ["web-report.json"]
        if missing:
            channels["web"] = {"status": "incomplete", "runs": 0, "failures": [
                {"source": lane, "status": "missing-evidence", "error": "缺少本轮检索式、证据链接或结果说明"} for lane in missing]}
    catalogue = json.loads((ROOT / "data/papers.json").read_text())
    applied = json.loads(review_input.read_text()) if review_input else {}
    applied = classify_restorations(applied, catalogue, plan["until"])
    ids = lambda key: [item["paper"]["id"] if "paper" in item else item["id"] for item in applied.get(key, [])]
    decisions = {key: ids(key) for key in ("included", "corrected", "deferred", "excluded")}
    reviewed = [item["paper"]["id"] for key in ("included", "corrected") for item in applied.get(key, [])
                if (item.get("qualityReview") or {}).get("reviewStatus") == "completed"]
    queue_path = ROOT / "work/collection/queue.json"
    queue = json.loads(queue_path.read_text()) if queue_path.exists() else {"items": []}
    state = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
    advanced = [name for name, info in channels.items() if info["status"] == "complete"]
    edition = briefing_entries(applied)
    if any(edition.values()) or not applied.get("withdrawn"):
        edition = complete_day_entries(edition, catalogue, plan["until"], run_dir.parent)
    briefing = write_briefing(run_dir, plan, applied, papers=edition)
    briefing_ids = [e["paper"]["id"] for kind in ("included", "corrected") for e in edition[kind]]
    publication = {"published": published, "coverage": "all-papers", "briefingPaperIds": briefing_ids}
    if edition.get("releases"):
        publication["familyReleaseIds"] = [e["paper"]["id"] for e in edition["releases"]]
    if briefing:
        publication["briefingSha256"] = hashlib.sha256(briefing.read_bytes()).hexdigest()
    write_run_notes(run_dir, plan, channels, applied, queue, published, notes)
    review = validate_review({
        "schemaVersion": 2, "date": plan["until"], "runDirectory": str(run_dir.relative_to(ROOT)),
        "baseCommit": subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip(),
        "plan": plan, "channels": channels, "decisions": decisions, "qualityReviewedIds": reviewed,
        "queue": {"open": sum(1 for item in queue["items"] if item.get("open")), "total": len(queue["items"])},
        "briefing": str(briefing.relative_to(ROOT)) if briefing else None,
        "publication": publication, "checkpoint": {"advanced": advanced,
                        "kept": sorted(set(channels) - set(advanced))}, "notes": notes,
    })
    (run_dir / "review.json").write_text(json.dumps(review, ensure_ascii=False, indent=2) + "\n")
    state.setdefault("channels", {}).update({name: plan["until"] for name in advanced})
    # Seed each weekly clock before advancing its daily checkpoint.
    previous = plan.get("previousCheckpoint", {})
    for name in set(advanced) & {"fulltext", "reports"}:
        state.setdefault("backfills", {}).setdefault(name, previous.get("channels", {}).get(name, plan["until"]))
    for name in set(advanced) & set(plan.get("backfillChannels", [])):
        state.setdefault("backfills", {})[name] = plan["until"]
    temporary = STATE_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    os.replace(temporary, STATE_PATH)
    print(f"已记录 {run_dir.relative_to(ROOT)}/review.json；推进渠道：{', '.join(advanced) or '无'}；"
          f"保留：{', '.join(review['checkpoint']['kept']) or '无'}。")
    # Delivery has its own receipts; a failure never rolls back research checkpoints.
    from send_briefing import CONFIG, send_pending
    if CONFIG.exists():
        try:
            result = send_pending()
        except (RuntimeError, ValueError, OSError, KeyError) as error:
            print(f"研究记录已保存；飞书小报待重试：{error}", file=sys.stderr)
            return 1
        print("飞书小报：" + json.dumps(result, ensure_ascii=False))
        if any(item["status"] == "failed" for item in result):
            return 1


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--dry-run", action="store_true", help="Preview without fetching or writing")
    cli.add_argument("--channels", help="Comma-separated subset of channels to plan, e.g. arxiv")
    cli.add_argument("--finish", type=Path, metavar="RUN_DIR", help="Write review.json and advance completed channels")
    cli.add_argument("--review-input", type=Path, help="File passed to apply_review.py for this run")
    cli.add_argument("--published", action="store_true", help="Public changes were pushed and checked online")
    cli.add_argument("--note", action="append", default=[], help="Gap or follow-up to keep in review.json")
    cli.add_argument("--defer-channel", choices=sorted(CHANNELS), help="Record a provider-announced cooldown without advancing its checkpoint")
    cli.add_argument("--retry-after", type=date.fromisoformat)
    cli.add_argument("--reason")
    args = cli.parse_args()
    try:
        state = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
        if args.defer_channel:
            if not args.retry_after or not args.reason:
                cli.error("冷却需要 --retry-after 和 --reason，日期来自供应商提示")
            state.setdefault("cooldowns", {})[args.defer_channel] = {"retryAfter": args.retry_after.isoformat(), "reason": args.reason}
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            temporary = STATE_PATH.with_suffix(".tmp")
            temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
            os.replace(temporary, STATE_PATH)
            print(f"{args.defer_channel} 冷却至 {args.retry_after}；检查点未推进。")
            return 0
        if args.finish:
            return finish(args.finish.resolve(), args.review_input, args.published, args.note) or 0
        only = set(args.channels.split(",")) if args.channels else None
        if only and only - CHANNELS.keys():
            cli.error("未知检索渠道")
        plan = plan_window(datetime.now(TIMEZONE).date(), state, only)
    except (ValueError, TypeError, AttributeError) as error:
        cli.error(f"每日检索检查点或记录无效：{error}")
    if args.dry_run:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0

    stamp = datetime.now(TIMEZONE).strftime("%Y-%m-%d/%H%M%S-%f")
    run_dir = ROOT / "work/collection/daily" / stamp
    run_dir.mkdir(parents=True, exist_ok=True)
    plan["runDirectory"] = str(run_dir.relative_to(ROOT))
    (run_dir / "plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(plan, ensure_ascii=False, indent=2), flush=True)
    status = run_automatic(plan, run_dir)
    if not plan["groups"]:
        print("今天没有到期的检索渠道。")
    elif status:
        print("部分来源失败或截断；对应渠道的检查点不会推进，下次继续。", file=sys.stderr)
    for item in plan["manual"]:
        print(f"今日到期的手动渠道 {item['channel']}：{item['todo']}")
    print("候选已并入 work/collection/queue.json；用 npm run queue -- top 查看待审。")
    return status


if __name__ == "__main__":
    sys.exit(main())

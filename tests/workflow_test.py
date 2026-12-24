import copy
import importlib.util
import json
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


queue = load("review_queue")
daily = load("collect_daily")
apply_review = load("apply_review")

REVIEW = {"reviewStatus": "completed", "claim": "c", "contribution": "c", "evidence": "e", "limitations": "l",
          "value": "v", "reproducibility": "r", "conclusion": "证据已支持", "sources": ["https://a"], "readScope": "方法与实验"}
VALUE = {"decision": "include", "closestId": "old", "comparison": "相对直接前作增加受控评测",
         "priorJudgment": "前作只比较固定阈值，两个模型的复核量并不相等。",
         "countercheck": "调参后优势缩小，固定样本量后仍可比较两种阈值。", "reason": "在固定复核量下比较召回率。"}
PAPER = {"id": "arxiv-2610.00001", "title": "New", "date": "2026-10-10", "updated": "2026-10-10", "category": 1,
         "section": "industry-models", "topicId": "tabular-releases", "status": "preprint", "venue": "预印本", "summary": "s",
         "url": "https://arxiv.org/abs/2610.00001", "pdf": None, "code": None}


class QueueTests(unittest.TestCase):
    def test_invalid_batch_does_not_partially_save_screening(self):
        import tempfile
        import json
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            q, notes, batch = root / "queue.json", root / "notes.json", root / "batch.json"
            q.write_text(json.dumps({"items": [{"id": "known", "title": "Known"}]}))
            batch.write_text(json.dumps([
                {"id": "known", "verdict": "needs-fulltext", "reason": "read abstract"},
                {"id": "unknown", "verdict": "not-relevant", "reason": "invalid"}]))
            before = q.read_bytes()
            with patch.object(queue, "QUEUE", q), patch.object(queue, "SCREENING", notes):
                with self.assertRaises(ValueError):
                    queue.screen_batch(batch)
            self.assertFalse(notes.exists())
            self.assertEqual(q.read_bytes(), before)

    def test_packet_bounds_context_but_keeps_old_low_score_leads(self):
        items = [{"id": str(i), "open": True, "abstract": "x" * 2000,
                  "firstSeen": f"2026-10-{30-i:02d}", "previousDecision": {"large": "private notes"}}
                 for i in range(10)]
        packet = queue.review_packet(items, limit=2, backlog=2)
        self.assertEqual([i["id"] for i in packet["items"]], ["0", "1", "9", "8"])
        self.assertEqual(packet["openTotal"], 10)
        self.assertEqual(len(items), 10)
        self.assertTrue(all(len(i["abstract"]) == 1600 and i["abstractTruncated"] for i in packet["items"]))
        self.assertTrue(all("previousDecision" not in i for i in packet["items"]))

    def test_triage_uses_research_question_not_discovery_volume(self):
        pattern = queue.re.compile("tabular", queue.re.I)
        strong = {"title": "Tabular X", "abstract": "a", "discoveredVia": ["models", "openalex:semantic:a", "https://iclr.cc"]}
        weak = {"title": "X", "abstract": "tabular", "discoveredVia": ["models", "methods-and-causal"]}
        self.assertGreater(queue.score(strong, pattern), queue.score(weak, pattern))
        self.assertEqual(queue.score(weak, pattern), 1)
        repeated = {**weak, "discoveredVia": ["openalex:semantic", "openalex:references", "openalex:fulltext",
                                             "consensus:models", "consensus:methods"], "timeClass": "new"}
        self.assertEqual(queue.score(weak, pattern), queue.score(repeated, pattern))
        topical = {"title": "Tabular Foundation Models", "abstract": "An overview of tabular data."}
        for title, abstract in [("Tabular Foundation Models", "We test for leakage across datasets."),
                                ("Schema matching", "We compare the cost of retrieving candidates."),
                                ("Decision-focused learning", "We measure downstream regret."),
                                ("KV cache reuse", "Peak memory and latency across batch sizes.")]:
            with self.subTest(title=title):
                self.assertGreater(queue.score({"title": title, "abstract": abstract}, pattern),
                                   queue.score(topical, pattern))
        self.assertLess(queue.score({"title": "Figure 4. Tabular benchmark", "abstract": "Tabular"}, pattern),
                        queue.score(weak, pattern))

    def test_fulltext_and_update_checks_do_not_use_first_read_or_backlog_slots(self):
        note = {"verdict": "needs-fulltext", "reason": "check budget", "sourceUpdated": "2026-10-10"}
        items = [{"id": "waiting", "open": True, "screen": note},
                 {"id": "changed", "open": True, "reviewState": "existing-check-update", "screen": note,
                  "officialDecision": "Accept", "existingIds": ["old-id"]},
                 {"id": "done", "open": False, "screen": note},
                 {"id": "new", "open": True}, {"id": "older", "open": True}]
        packet = queue.review_packet(items, limit=1, backlog=1)
        self.assertEqual([i["id"] for i in packet["items"]], ["new", "older"])
        self.assertEqual((packet["openTotal"], packet["pendingFulltext"], packet["updateTotal"]), (4, 1, 1))
        self.assertEqual(packet["updateChecks"], [{"id": "changed", "officialDecision": "Accept", "existingIds": ["old-id"]}])
        follow_up = queue.review_packet(items, follow_up=True)
        self.assertEqual([(i["id"], i["followUpReason"]) for i in follow_up["items"]], [("waiting", "check budget")])

    def test_same_version_needs_one_read_but_keeps_both_sources(self):
        first = {"open": True, "title": "Same title", "id": "p", "updated": "2026-10-10", "url": "https://a"}
        leads = [first, {**first, "url": "https://b"}, {**first, "updated": "2026-10-11"},
                 {**first, "id": "q", "url": "https://c"}]
        packet = queue.review_packet(leads)
        self.assertEqual((packet["openTotal"], packet["selected"]), (4, 3))
        self.assertEqual(packet["items"][0]["otherUrls"], ["https://b"])
        self.assertNotIn("otherUrls", first)

    def test_new_version_reopens_fulltext_lead(self):
        from unittest.mock import patch
        note = {"title": "Example previously screened paper", "url": "https://example.org/p",
                "verdict": "needs-fulltext", "sourceUpdated": "2026-10-10", "reason": "check budget"}
        lead = {"title": note["title"], "url": note["url"], "updated": note["sourceUpdated"]}
        with patch.object(queue, "merge_candidates", side_effect=lambda items, _: [
                {**i, "reviewState": "needs-review"} for i in items]):
            pending = queue.refresh([lead], [note])
            self.assertEqual(queue.review_packet(pending)["pendingFulltext"], 1)
            newer = queue.refresh([{**pending[0], "updated": "2026-10-11"}], [note])
            self.assertEqual(queue.review_packet(newer)["selected"], 1)
            self.assertNotIn("screen", newer[0])

    def test_priority_keeps_indirect_leads_below_a_direct_comparison(self):
        pattern = queue.re.compile("tabular|KV.cache", queue.re.I)
        direct = queue.score({"title": "TabPFN calibration", "abstract": "We compare held-out tasks."}, pattern)
        for item in [
            {"title": "Tabular reinforcement learning", "abstract": "We bound regret."},
            {"title": "KV cache in autoregressive decoding", "abstract": "Latency and peak memory after prefill."},
            {"title": "Pretrained tabular foundation models predictions", "url": "https://doi.org/10.5281/zenodo.123",
             "abstract": "The archive covers three benchmarks."},
        ]:
            self.assertLess(queue.score(item, pattern), direct)
        self.assertEqual(queue.score({"title": "Prompt optimization for decision models"}, pattern), direct)
        self.assertGreater(queue.score({"title": "TabPFN calibration", "abstract": "External validation."}, pattern), direct)
        reopened = {"open": True, "previousDecision": {"restoreWhen": "增加等预算对照", "reason": "内部记录"}}
        packet = queue.review_packet([reopened])["items"][0]
        self.assertEqual(packet["restoreWhen"], "增加等预算对照")
        self.assertNotIn("previousDecision", packet)

    def test_only_verified_highlights_and_their_linked_findings_are_reused(self):
        import hashlib
        import tempfile
        from send_briefing import with_site_link
        with tempfile.TemporaryDirectory() as tmp:
            daily = Path(tmp)
            self.assertEqual(queue.recent_highlights(daily), {})
            for day in range(1, 7):
                date = f"2026-10-{day:02d}"
                run = daily / date / "run"
                run.mkdir(parents=True)
                title = "今日看点" if day % 2 else "今天的看点"
                body = (f"## {title}\n\n**预算相同时怎么选？** [A](https://a) 和 [B](https://b)\n\n"
                        "## 按方向浏览\n\n- **议题**　发现一。 用途一。 [A](https://a)\n- 发现二。 用途二。 [B](https://b)\n"
                        "- 其余论文。 [C](https://c)\n\n## 论文更正\n\n**旧标题**")
                if day == 4:
                    body = "## 按方向浏览\n\n**无看点**"
                digest = hashlib.sha256(with_site_link(body).encode()).hexdigest()
                (run / "briefing.md").write_text(body + ("未发布的修改" if day == 5 else ""))
                (run / "feishu-delivery.json").write_text(json.dumps({
                    "status": "pending" if day == 6 else "verified", "date": date, "bodySha256": digest}))
            history = queue.recent_highlights(daily, limit=2)
            self.assertEqual(queue.recent_highlights(daily, public_urls={"https://a", "https://c"}), {})
            self.assertEqual(queue.recent_highlights(daily, limit=2, public_urls={"https://a", "https://b"}), history)
            self.assertEqual(list(history), ["2026-10-03", "2026-10-02"])
            for topics in history.values():
                self.assertEqual(topics, [{"headline": "预算相同时怎么选？", "findings": ["发现一。", "发现二。"]}])

    def test_existing_papers_reopen_only_on_new_revision_or_venue(self):
        papers = {"p": {"updated": "2026-10-01", "status": "preprint"}}
        self.assertFalse(queue.needs_update_check({"existingIds": ["p"], "updated": "2026-10-01"}, papers))
        self.assertTrue(queue.needs_update_check({"existingIds": ["p"], "updated": "2026-10-05"}, papers))
        self.assertTrue(queue.needs_update_check({"existingIds": ["p"], "officialDecision": "Accept"}, papers))

    def test_repository_labels_do_not_reopen_reviewed_preprints(self):
        papers = {"p": {"updated": "2026-11-09", "status": "preprint", "venue": "预印本"}}
        for venue in ("预印本", "arXiv (Cornell University)", "bioRxiv",
                      "预印本；作者标注 Workshop 录用"):
            with self.subTest(venue=venue):
                candidate = {"existingIds": ["p"], "updated": "2026-11-09", "venue": venue}
                self.assertFalse(queue.needs_update_check(candidate, papers))
                candidate["updated"] = "2026-11-10"
                self.assertTrue(queue.needs_update_check(candidate, papers))

    def test_new_conference_venue_still_triggers_verification(self):
        papers = {"p": {"updated": "2026-11-09", "status": "preprint", "venue": "预印本"}}
        candidate = {"existingIds": ["p"], "updated": "2026-11-09", "venue": "NeurIPS 2026"}
        self.assertTrue(queue.needs_update_check(candidate, papers))
        papers["p"]["venue"] = "NeurIPS 2026"
        self.assertFalse(queue.needs_update_check(candidate, papers))


class ApplyReviewTests(unittest.TestCase):
    def setUp(self):
        self.catalogue = {"categories": [{"id": 1, "code": "01", "name": "改名后的方向", "children": [
            {"id": PAPER["section"], "name": "子方向", "children": [
                {"id": PAPER["topicId"], "code": "01.01.01", "name": "议题"}]}]}],
                          "papers": [{**PAPER, "id": "old", "url": "https://x/old", "addedAt": "2026-10-01"}]}
        self.decisions, self.registry = [], {"families": []}

    def run_apply(self, bundle):
        return apply_review.apply(bundle, self.catalogue, self.decisions, self.registry)

    def run_review_cli(self, bundle, *options):
        import io
        import tempfile
        from contextlib import redirect_stdout
        from unittest.mock import patch

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        files = {"data/papers.json": self.catalogue, "research/decisions.json": self.decisions,
                 "research/model-families.json": self.registry, "research/withheld-papers.json": {"papers": []}}
        before = {}
        for name, content in files.items():
            path = root / name
            path.parent.mkdir(exist_ok=True)
            # A needless rewrite of a compact source is observable even when the JSON is equivalent.
            path.write_text(json.dumps(content))
            before[name] = path.read_bytes()
        source = root / "review-input.json"
        source.write_text(json.dumps(bundle))
        output = io.StringIO()
        args = ["apply_review.py", str(source), *options]
        with patch.object(apply_review, "ROOT", root), patch.object(sys, "argv", args), redirect_stdout(output):
            self.assertEqual(apply_review.main(), 0)
        changed = {name for name in files if (root / name).read_bytes() != before[name]}
        return root, changed, output.getvalue()

    def test_zero_admissions_only_records_decisions_and_makes_no_briefing(self):
        day = "2026-12-24"
        deferred = {"id": "d", "title": "D", "url": "https://d", "reason": "与前作结论相同，待独立对照。"}
        for entries in ([], [deferred]):
            with self.subTest(entries=entries):
                bundle = {"date": day, "deferred": entries}
                root, changed, output = self.run_review_cli(bundle)
                self.assertEqual(changed, {"research/decisions.json"} if entries else set())
                records = json.loads((root / "research/decisions.json").read_text())
                self.assertEqual([record["decision"] for record in records], ["deferred"] * len(entries))
                self.assertNotIn("record:updates", output)
                self.assertIsNone(daily.write_briefing(root, {"until": day}, bundle))
                self.assertFalse((root / "briefing.md").exists())

    def test_preflight_exposes_the_research_decision_without_writing(self):
        review = {**REVIEW, "claim": "固定复核量后两个模型的召回率顺序改变。", "evidence": "同一测试集上的两种阈值对照"}
        entry = {"paper": PAPER, "qualityReview": review, "valueAssessment": VALUE,
                 "brief": "固定复核量会改变排名。", "readingValue": "选择同预算下的拦截模型。"}
        _, changed, output = self.run_review_cli({"date": "2026-12-24", "included": [entry]}, "--dry-run")
        self.assertEqual(changed, set())
        for key in ("closestId", "priorJudgment", "comparison", "countercheck", "reason"):
            self.assertIn(VALUE[key], output)
        self.assertIn(review["claim"], output)
        self.assertIn(review["evidence"], output)
        self.assertIn("改为 deferred", output)

    def test_whitespace_does_not_count_as_a_finding(self):
        with self.assertRaisesRegex(ValueError, "claim"):
            apply_review.check_review({**REVIEW, "claim": "  "}, PAPER["id"])

    def family_release(self):
        card = {**PAPER, "id": "model", "status": "report", "venue": "官方模型说明",
                "url": "https://example.org/model/v2"}
        return {"paper": card, "family": "ExampleFM", "familyRelease": True, "valueAssessment": VALUE,
                "qualityReview": {**REVIEW, "sources": [card["url"]]},
                "brief": "第二代首次开放本地推理权重。", "readingValue": "现在能在内网数据上复测现有基线。"}

    def test_release_needs_explicit_approval_official_source_and_independent_value(self):
        entry = self.family_release()
        for update in ({"family": ""}, {"qualityReview": REVIEW}, {"readingValue": " "},
                       {"paper": PAPER}, {"paper": {**entry["paper"], "venue": "模型榜单"}},
                       {"valueAssessment": {**VALUE, "decision": "defer"}}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                self.run_apply({"date": "2026-10-16", "included": [{**entry, **update}]})
        unselected = {**entry, "familyRelease": False}
        self.run_apply({"date": "2026-10-16", "included": [unselected]})
        self.assertNotIn("familyRelease", self.decisions[0])
        self.assertIsNone(daily.write_briefing(None, {}, {"included": [unselected]}))

    def test_family_release_only_and_mixed_issues_keep_separate_counts_and_links(self):
        import send_briefing as sender
        from unittest.mock import patch
        day, release = "2026-10-16", self.family_release()
        paper = {"paper": PAPER, "family": "OtherFM", "brief": "模型比较。", "readingValue": "应固定复核量。",
                 "qualityReview": REVIEW, "valueAssessment": VALUE}
        for entries in ([release], [release, paper]):
            with self.subTest(size=len(entries)):
                root, _, _ = self.run_review_cli({"date": day, "included": entries})
                run = root / "daily" / day / "run"
                run.mkdir(parents=True)
                (run / "plan.json").write_text(json.dumps({"until": day, "groups": [], "requireReadingValue": True}))
                with patch.object(daily, "ROOT", root), patch.object(daily, "STATE_PATH", root / "state.json"), \
                        patch.object(sender, "CONFIG", root / "no-delivery"):
                    daily.finish(run, root / "review-input.json", True, [])
                    # A later batch can recover the approved release from today's decision log.
                    catalogue = json.loads((root / "data/papers.json").read_text())
                    later = daily.complete_day_entries({"included": [], "corrected": []}, catalogue, day, run.parent)
                    self.assertEqual([e["paper"]["id"] for e in later["releases"]], ["model"])
                prepared = sender.prepare(run, root)
                self.assertEqual(prepared["familyReleaseIds"], ["model"])
                self.assertEqual(prepared["paperIds"], [PAPER["id"]] if paper in entries else [])
                body = prepared["body"]
                before, releases = body.split("## 模型家族动态")
                self.assertNotIn(release["paper"]["url"], before)
                for field in ("family", "brief", "readingValue"):
                    self.assertIn(release[field], releases)
                self.assertEqual(releases.count(release["paper"]["url"]), 1)
                if paper in entries:
                    self.assertIn("本期新收 1 篇论文。", before)
                    self.assertIn(PAPER["url"], before)
                else:
                    self.assertNotIn("篇论文", body)
                    self.assertNotIn("按方向浏览", body)
                (root / "research/model-families.json").write_text('{"families":[]}')
                with self.assertRaisesRegex(ValueError, "登记表"):
                    sender.prepare(run, root)

    def test_updated_model_card_can_compare_its_previous_version_without_overwriting_a_paper(self):
        release = self.family_release()
        release["paper"]["id"] = "old"
        update = {"date": "2026-10-16", "corrected": [release]}
        with self.assertRaisesRegex(ValueError, "覆盖已有论文"):
            self.run_apply(update)
        self.catalogue["papers"][0].update(status="report", venue="模型卡")
        self.run_apply(update)
        self.assertEqual(self.decisions[0]["brief"], release["brief"])
        self.assertTrue(self.decisions[0]["familyRelease"])
        self.assertEqual(daily.briefing_entries(update)["corrected"], [])
        self.assertEqual(self.catalogue["papers"][0]["addedAt"], "2026-10-01")

    def test_inclusion_updates_catalogue_decisions_and_family(self):
        self.run_apply({"date": "2026-10-16", "included": [{"paper": PAPER, "qualityReview": REVIEW, "valueAssessment": VALUE, "brief": "b", "readingValue": "提供同预算的比较基线。", "family": "NewFM"}],
                        "deferred": [{"id": "d", "title": "D", "url": "https://d", "sourceUpdated": "2026-10-01", "reason": "需全文"}]})
        self.assertEqual([p["id"] for p in self.catalogue["papers"]], ["old", PAPER["id"]])
        self.assertEqual([d["decision"] for d in self.decisions], ["included", "deferred"])
        self.assertEqual(self.registry["families"][0]["paperIds"], [PAPER["id"]])
        self.assertEqual(self.decisions[0]["readingValue"], "提供同预算的比较基线。")

    def test_relevance_without_a_distinct_reading_value_cannot_be_admitted(self):
        entry = {"paper": PAPER, "qualityReview": REVIEW, "valueAssessment": VALUE, "brief": "同一项实验。"}
        for value in (None, "  ", entry["brief"]):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "readingValue"):
                self.run_apply({"date": "2026-12-10", "included": [{**entry, "readingValue": value}]})

    def test_increment_needs_a_real_comparator_or_an_explicit_gap(self):
        entry = {"paper": PAPER, "qualityReview": REVIEW, "valueAssessment": VALUE,
                 "brief": "独立测试召回更高。", "readingValue": "固定复核量再比较。"}
        gap = {k: v for k, v in VALUE.items() if k != "closestId"}
        for update in (gap, {**gap, "coverageGap": " "}, {**VALUE, "coverageGap": "重复"},
                       {**VALUE, "closestId": "missing"}, {**VALUE, "closestId": PAPER["id"]},
                       {**VALUE, "countercheck": ""}, {**VALUE, "countercheck": VALUE["reason"]},
                       {k: v for k, v in VALUE.items() if k != "priorJudgment"},
                       {**VALUE, "priorJudgment": VALUE["reason"]}):
            with self.subTest(update=update), self.assertRaises(ValueError):
                self.run_apply({"date": "2026-12-17", "included": [{**entry, "valueAssessment": update}]})
        with self.assertRaisesRegex(ValueError, "closestId"):
            self.run_apply({"date": "2026-12-17", "included": [entry], "withdrawn": [{"id": "old"}]})
        with self.assertRaisesRegex(ValueError, "证据已支持"):
            self.run_apply({"date": "2026-12-17", "included": [
                {**entry, "qualityReview": {**REVIEW, "conclusion": "有迹象但证据不足"}}]})
        self.assertEqual(len(self.catalogue["papers"]), 1)
        self.run_apply({"date": "2026-12-17", "included": [
            {**entry, "valueAssessment": {**gap, "coverageGap": "现有三种方法都没拆分标注成本。"}}]})
        self.assertEqual(self.decisions[0]["brief"], entry["brief"])

    def test_transfer_and_restoration_need_specific_evidence(self):
        entry = {"paper": {**PAPER, "topicId": "llm-efficiency-transfer"}, "qualityReview": REVIEW,
                 "valueAssessment": VALUE, "brief": "比较静态缓存。", "readingValue": "测量多次查询的成本。"}
        with self.assertRaisesRegex(ValueError, "transferEvidence"):
            apply_review.check_increment(entry, {"old"})
        value = {**VALUE, "transferEvidence": "不可变命中块供一组查询共享，已度量物理读流量。"}
        entry["valueAssessment"] = value
        archive = {"papers": [{"paper": entry["paper"]}]}
        with self.assertRaisesRegex(ValueError, "restorationEvidence"):
            apply_review.apply({"date": "2026-12-17", "included": [entry]}, self.catalogue,
                               self.decisions, self.registry, archive)
        value["restorationEvidence"] = "新版补齐同硬件下的静态缓存重读对照。"
        apply_review.check_increment(entry, {"old"}, restoring=True)

    def test_direction_headings_link_to_catalogue_and_corrections_stand_alone(self):
        edition = {"included": [{"paper": {**PAPER, "aliases": ["NewFM"]}, "brief": "一句话。", "readingValue": "可据此选对照。"}],
                   "corrected": [{"paper": self.catalogue["papers"][0], "brief": "补记录用。"}]}
        digest = apply_review.direction_digest(edition, self.catalogue, daily.SITE, "本期收录。")
        headings = [line for line in digest.splitlines() if line.startswith("#")]
        self.assertEqual(headings, ["## 按方向浏览", f"### [改名后的方向]({daily.SITE}?category=1&sort=added)", "## 论文更正"])
        self.assertIn("- **议题**　一句话。 可据此选对照。 [NewFM](https://arxiv.org/abs/2610.00001)", digest)
        self.assertIn("## 论文更正\n\n- [New](https://x/old) 补记录用。", digest)
        only_corrections = apply_review.direction_digest({"corrected": edition["corrected"]}, self.catalogue, daily.SITE, "更正 1 篇。")
        self.assertEqual(only_corrections, "## 论文更正\n\n更正 1 篇。\n\n- [New](https://x/old) 补记录用。")
        with self.assertRaisesRegex(ValueError, "主路径"):
            apply_review.direction_digest({"included": [{"paper": {**PAPER, "topicId": "unknown"}, "brief": "b"}]},
                                         self.catalogue, daily.SITE, "")

    def test_abstract_only_reviews_and_missing_reasons_are_rejected(self):
        for bundle in [{"date": "d", "included": [{"paper": PAPER, "qualityReview": {**REVIEW, "reviewStatus": "partial"}, "brief": "b"}]},
                       {"date": "d", "included": [{"paper": PAPER, "qualityReview": REVIEW}]},
                       {"date": "d", "included": [{"paper": PAPER, "qualityReview": {**REVIEW, "conclusion": "很好"}, "brief": "b"}]},
                       {"date": "d", "excluded": [{"id": "e", "title": "E", "url": "https://e", "reason": ""}]}]:
            with self.subTest(bundle=bundle), self.assertRaises(ValueError):
                self.run_apply(copy.deepcopy(bundle))

    def test_correction_keeps_original_collection_date(self):
        fixed = {**PAPER, "id": "old", "url": "https://x/old", "summary": "corrected"}
        self.run_apply({"date": "2026-10-16", "corrected": [{"paper": fixed, "qualityReview": REVIEW, "brief": "b"}]})
        self.assertEqual(self.catalogue["papers"][0]["addedAt"], "2026-10-01")
        self.assertEqual(self.decisions[0]["decision"], "existing")

    def test_supported_evidence_without_value_approval_cannot_be_included(self):
        for value in (None, {**VALUE, "decision": "defer"}, {**VALUE, "comparison": " "}):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.run_apply({"date": "2026-11-17", "included": [
                    {"paper": PAPER, "qualityReview": REVIEW, "valueAssessment": value, "brief": "b"}]})
        self.assertEqual(len(self.catalogue["papers"]), 1)

    def test_withdrawal_archives_dates_history_and_preserves_same_day_inclusion(self):
        self.catalogue["collectionUpdates"] = [
            {"date": "2026-10-01", "added": ["old"], "updated": []},
            {"date": "2026-11-17", "added": [], "updated": ["old"]}]
        self.decisions.append({"id": "old", "reviewedAt": "2026-11-17", "decision": "included"})
        archive = {"papers": []}
        bundle = {"date": "2026-11-17", "withdrawn": [{"id": "old", "decision": "deferred",
                  "reason": "核心对照未完成", "restoreWhen": "补齐同预算对照", "qualityReview": REVIEW,
                  "valueAssessment": {**VALUE, "decision": "defer"}}]}
        apply_review.apply(bundle, self.catalogue, self.decisions, self.registry, archive)
        self.assertEqual(self.catalogue["papers"], [])
        self.assertEqual(self.catalogue["collectionUpdates"], [])
        self.assertEqual(self.catalogue["updatedAt"], "2026-11-17")
        self.assertEqual(archive["papers"][0]["paper"]["addedAt"], "2026-10-01")
        self.assertEqual(archive["papers"][0]["paper"]["date"], PAPER["date"])
        self.assertEqual(archive["papers"][0]["collectionHistory"], [
            {"date": "2026-10-01", "kind": "added"}, {"date": "2026-11-17", "kind": "updated"}])
        self.assertEqual([d["decision"] for d in self.decisions], ["included", "deferred"])
        candidate = {"id": "old", "title": PAPER["title"], "url": "https://x/old", "existingIds": [], "updated": PAPER["updated"]}
        queue.apply_decisions([candidate], self.decisions)
        self.assertEqual(candidate["reviewState"], "deferred")
        candidate["updated"] = "2026-11-18"
        queue.apply_decisions([candidate], self.decisions)
        self.assertEqual(candidate["reviewState"], "needs-review")

    def test_public_paper_cannot_be_excluded_without_archiving(self):
        with self.assertRaisesRegex(ValueError, "withdrawn"):
            self.run_apply({"date": "2026-11-17", "excluded": [
                {"id": "old", "title": "Old", "url": "https://x/old", "reason": "价值有限"}]})

    def test_conflicting_decisions_cannot_change_publication_state(self):
        with self.assertRaisesRegex(ValueError, "多个决定"):
            self.run_apply({"date": "2026-11-17", "included": [{"paper": PAPER}],
                            "withdrawn": [{"id": PAPER["id"]}]})



class BriefingTests(unittest.TestCase):
    def test_each_highlight_needs_originals_and_a_private_reason(self):
        import tempfile
        first = {"paper": PAPER, "brief": "先比较。", "readingValue": "再选择。", "whyNow": "与上期相反的独立对照"}
        second = {"paper": {**PAPER, "id": "b", "title": "Other", "url": "https://example.org/b"},
                  "whyNow": "首次验证按人留出"}
        a, b = f"[New]({PAPER['url']})", "[Other](https://example.org/b)"
        plan = daily.plan_window(daily.date(2026, 12, 17), {})
        self.assertTrue(plan["requireHighlightReason"])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "briefing-highlights.md"
            def read(body, entries):
                path.write_text("## 今日看点\n\n" + body)
                return daily.read_highlights(path, entries, require_reason=True)
            same = f"**两个方法的差异来自哪里？** {a} 与 {b} 的对照。"
            other = f"**换医院后呢？** {b} 的对照。"
            self.assertIn(same, read(same, [first, second]))
            for bad in (same + "\n\n**缺链接** 只有文字。", same + "\n\n" + other, a, "## 其他\n" + same):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    read(bad, [first, second])
            for value in (" ", None, first["brief"], first["readingValue"]):
                with self.assertRaisesRegex(ValueError, "whyNow"):
                    read(same, [{**first, "whyNow": value}, second])
            body = read(f"**怎样选？** {a}\n\n{other}", [first, second])
            self.assertNotIn(first["whyNow"], body)
            self.assertIn(other, body)

    def test_restored_paper_goes_to_corrections_without_a_stale_highlight(self):
        import tempfile
        paper = {**PAPER, "addedAt": "2026-10-16"}
        applied = daily.classify_restorations({"included": [{"paper": PAPER, "brief": "补齐独立留出对照。"}]},
                                             {"papers": [paper]}, "2026-12-17")
        self.assertFalse(applied["included"])
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            (run / "briefing-highlights.md").write_text("旧稿")
            body = daily.write_briefing(run, {"until": "2026-12-17"}, applied).read_text()
            self.assertIn("恢复收录。补齐独立留出对照。", body)
            self.assertNotIn("旧稿", body)
            self.assertNotIn("新收", body)

    def test_briefing_holds_conclusions_and_run_notes_hold_process(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            (run / "briefing-highlights.md").write_text(f"## 今天的看点\n\n[New]({PAPER['url']}) 的发现。")
            plan = {"until": "2026-10-16"}
            channels = {"arxiv": {"status": "complete"}, "formal": {"status": "not-due"},
                        "fulltext": {"status": "incomplete", "failures": [{"status": "truncated", "error": "needs key"}]}}
            applied = {"included": [{"paper": {**PAPER, "category": 1}, "qualityReview": REVIEW, "brief": "一句话"}],
                       "deferred": [{"title": "D", "url": "https://d", "reason": "需全文"}]}
            queue_state = {"items": [{"open": True, "reviewState": "existing-check-update"}, {"open": True}]}
            text = daily.write_briefing(run, plan, applied).read_text()
            cats = json.loads((daily.ROOT / "data/papers.json").read_text())["categories"]
            cat = next(c for c in cats if c["id"] == PAPER["category"])
            for expected in ["本期新收 1 篇论文。", "## 今天的看点",
                             f"### [{cat['name']}]({daily.SITE}?category=1&sort=added)", "一句话"]:
                self.assertIn(expected, text)
            self.assertLess(text.index("今天的看点"), text.index("按方向浏览"))
            self.assertLess(text.index("按方向浏览"), text.index("本期新收"))
            for process in ["暂缓", "队列", "OpenAlex", "上线", "贡献：", REVIEW["limitations"] + " "]:
                self.assertNotIn(process, text)
            notes = daily.write_run_notes(run, plan, channels, applied, queue_state, False, ["note"]).read_text()
            for expected in ["OpenAlex 全文：1 项未完成（needs key）", "尚未上线", "- note", "[D](https://d)：需全文",
                             "待审队列：2 条，其中待核对更新 1 条"]:
                self.assertIn(expected, notes)
            self.assertIsNone(daily.write_briefing(run, plan, {"deferred": applied["deferred"]}))

    def test_model_release_is_not_a_paper_but_html_research_report_is(self):
        def report(venue, url, pdf=None):
            return {"paper": {**PAPER, "status": "report", "venue": venue, "url": url, "pdf": pdf}}
        model = report("官方模型说明", "https://huggingface.co/org/model", "https://example.org/model-card.pdf")
        project = report("开源项目 · 官方文档", "https://github.com/org/project")
        for label in ("官方文档", "模型权重", "榜单", "Leaderboard", "Release Notes"):
            self.assertFalse(apply_review.is_briefing_paper(report(label, "https://x", "https://x/file.pdf")["paper"]))
        html = report("研究技术报告", "https://example.org/research/report")
        paper = {"paper": PAPER}
        selected = daily.briefing_entries({"included": [model, html], "corrected": [project, paper]})
        self.assertEqual(selected, {"included": [html], "corrected": [paper]})
        self.assertIsNone(daily.write_briefing(None, {}, {"included": [model], "corrected": [project]}))

    def test_every_paper_is_indexed_even_without_highlights_or_in_an_old_selection(self):
        import tempfile
        featured = {"paper": PAPER, "brief": "主要发现。"}
        background = {"paper": {**PAPER, "id": "previous", "title": "Previous",
                                "date": "2025-01-01", "url": "https://example.org/previous"}, "brief": "补录的发现。"}
        corrected = {"paper": {**PAPER, "id": "correction", "url": "https://example.org/corrected"}, "brief": "更名。"}
        applied = {"included": [featured, background], "corrected": [corrected], "briefingPaperIds": [PAPER["id"]]}
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            plan = {"until": "2026-10-16"}
            for legacy_ids in ([PAPER["id"]], []):
                applied["briefingPaperIds"] = legacy_ids
                text = daily.write_briefing(run, plan, applied).read_text()
                self.assertNotIn("看点", text)
                directions, corrections = text.split("## 论文更正")
                self.assertIn("新收 2 篇论文（含补录 1 篇）", directions)
                self.assertEqual(directions.count(background["paper"]["url"]), 1)
                self.assertIn("2025-01 首发", directions)
                self.assertEqual(directions.count(PAPER["url"]), 1)
                self.assertNotIn(corrected["paper"]["url"], directions)
                self.assertIn(corrected["paper"]["url"], corrections)
            backfill = daily.write_briefing(run, plan, {"included": [background]}).read_text()
            self.assertIn("本期补录 1 篇论文。", backfill)
            self.assertIn("2025-01 首发", backfill)
            (run / "briefing-highlights.md").write_text(f"## 今日看点\n\n[New]({PAPER['url']}) 的发现。")
            highlights, directions = daily.write_briefing(run, plan, applied).read_text().split("## 按方向浏览")
            self.assertIn(PAPER["url"], highlights)
            self.assertNotIn(background["paper"]["url"], highlights)
            self.assertIn(background["paper"]["url"], directions)

    def test_daily_index_needs_public_value_for_every_new_paper(self):
        import tempfile
        entry = {"paper": PAPER, "brief": "比较了两类损失。"}
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder)
            plan = {"until": "2026-10-16", "requireReadingValue": True}
            with self.assertRaisesRegex(ValueError, "readingValue"):
                daily.write_briefing(run, plan, {"included": [entry]})
            entry["readingValue"] = "选择损失函数时可对照干净数据上的代价。"
            body = daily.write_briefing(run, plan, {"included": [entry]}).read_text()
            self.assertIn(entry["brief"] + " " + entry["readingValue"], body)

    def test_two_runs_and_manual_additions_share_one_daily_index(self):
        import tempfile
        day = "2026-10-16"
        first, second, manual = [{**PAPER, "id": key, "title": key, "url": "https://example.org/" + key,
                                  "addedAt": day, "summary": "已核验的发现。条件见原文。"} for key in ("first", "second", "manual")]
        catalogue = {"papers": [first, second, manual], "collectionUpdates": [{"date": day, "added": ["first", "second"]}]}
        current = {"included": [{"paper": second, "brief": "本轮发现。"}],
                   "corrected": [{"paper": first, "brief": "本日稍后修订。"}]}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            previous = root / "0900"
            previous.mkdir()
            (previous / "review-input.json").write_text(json.dumps({"included": [{"paper": first, "brief": "早一轮的短评。"}]}))
            result = daily.complete_day_entries(current, catalogue, day, root)
            empty = {"included": [], "corrected": []}
            self.assertEqual(len(daily.complete_day_entries(empty, catalogue, day, root)["included"]), 3)
            (previous / "feishu-delivery.json").write_text(json.dumps({"date": day, "status": "verified",
                                                                        "paperIds": ["first", "second", "manual"]}))
            self.assertEqual(daily.complete_day_entries(empty, catalogue, day, root), empty)
        self.assertEqual({r["paper"]["id"]: r["brief"] for r in result["included"]},
                         {"first": "早一轮的短评。", "second": "本轮发现。", "manual": "已核验的发现。"})
        self.assertFalse(result["corrected"])

    def test_highlights_require_the_matching_link_for_each_featured_paper(self):
        import tempfile
        other = {**PAPER, "title": "Other", "url": "https://doi.org/10.1234/a(b)"}
        entries = [{"paper": p} for p in (PAPER, other)]
        first, second = f"[New]({PAPER['url']})", f"[Other]({other['url']})"
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "briefing-highlights.md"
            for bad in ["New 与 Other", first + "。Other 的结果。", first + "。[Other](https://example.org/card)",
                        f"[New]({other['url']}) 与 [Other]({PAPER['url']})"]:
                path.write_text(bad)
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    daily.read_highlights(path, entries)
            path.write_text(first + "。" + second)
            self.assertEqual(daily.read_highlights(path, entries), path.read_text())

if __name__ == "__main__":
    unittest.main()

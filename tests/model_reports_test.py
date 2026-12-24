import json
import sys
import unittest
from datetime import date
from pathlib import Path
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import collect
import collect_daily as daily
import fetch_sources
import model_reports as reports
import review_queue

START, END = date(2026, 6, 23), date(2026, 12, 23)
CONFIG = {"tasks": ["tabular-classification"], "authors": [], "search": []}
FAMILY = {"name": "RefineICL", "sources": ["https://arxiv.org/abs/2609.27679"]}
REPO = "inclusionAI/LingSante-Pulse-RefineICL-2"
DOC = "refineicl-2-technical-report.pdf"
ROOT_URL = reports.HUB + "/" + REPO


def model(repo, files, when="2026-12-22T01:20:00Z", **extra):
    return {"id": repo, "lastModified": when, "siblings": [{"rfilename": f} for f in files], **extra}


def scan(rows, families=(FAMILY,), cfg=CONFIG, pages=None):
    def get(url):
        if url.startswith(reports.LIST + "?"):
            return json.dumps(rows), None
        return pages[url], None
    return reports.discover_reports(cfg, families, START, END, 5, get)


class ReportTest(unittest.TestCase):
    def test_new_repo_not_limited_to_previous_arxiv_url(self):
        docs, runs = scan([model(REPO, [DOC, "model.safetensors", "figures2/plot.pdf"])])
        self.assertEqual([d["url"] for d in docs], [ROOT_URL + "/blob/main/" + DOC])
        self.assertNotIn("date", docs[0])
        self.assertNotIn("updated", docs[0])
        self.assertTrue(runs[-1]["backfill"])
        self.assertTrue(all(r["status"] == "complete" for r in runs))
        self.assertEqual(collect.merge_candidates(docs, [{"id": "old", "url": FAMILY["sources"][0]}])[0]["existingIds"], [])

    def test_weight_release_and_task_pdf_do_not_become_papers(self):
        import tempfile
        docs, runs = scan([model(REPO, ["model.safetensors", "README.md"]),
                           model("demo/weather", ["weather_report.pdf"], tags=["tabular-regression"])],
                          pages={ROOT_URL + "/raw/main/README.md": "[model](./weights) Report forthcoming"})
        self.assertEqual(docs, [])
        self.assertTrue(any(r.get("scope") == "task-file-lead" for r in runs))
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "candidates-reports.json").write_text(json.dumps({"runs": runs}))
            leads = review_queue.family_release_leads(root)
            self.assertEqual([(r["families"], r["url"]) for r in leads], [(["RefineICL"], ROOT_URL)])
            self.assertNotIn("date", leads[0])

    def test_no_card_and_unregistered_family_can_be_found(self):
        docs, _ = scan([model("other/new", ["tabular-technical-report.pdf"]),
                        model("other/new2", ["paper.pdf"], tags=["tabular-foundation-model"])], ())
        self.assertEqual(len(docs), 2)

    def test_time_window_in_china_and_pagination_cutoff(self):
        url = reports.LIST + "?start"
        pages = {url: ([model("a/new", [], "2026-12-23T16:00:00Z"),
                        model("a/end", [], "2026-12-23T15:59:59Z")], reports.LIST + "?p2"),
                 reports.LIST + "?p2": ([model("a/start", [], "2026-06-22T16:00:00Z"),
                                        model("a/old", [], "2026-06-22T15:59:59Z")], reports.LIST + "?p3")}
        def get(page):
            rows, link = pages[page]
            return json.dumps(rows), link
        rows, run = reports.scan(url, START, END, 2, get)
        self.assertEqual(set(rows), {"a/start", "a/end"})
        self.assertEqual(run["status"], "complete")
        self.assertEqual(reports.scan(url, START, END, 1, get)[1]["status"], "truncated")

    def test_public_card_fallback_and_stale_relative_link(self):
        log = []
        def get(url):
            log.append(url)
            if url.startswith(reports.LIST):
                return json.dumps([model(REPO, ["README.md", DOC])]), None
            if url.endswith("README.md"):
                raise HTTPError(url, 403, "denied", {}, None)
            return REPO + '<a href="https://arxiv.org/pdf/2609.27679v2">Paper</a><a href="missing.pdf">Report</a>', None
        docs, runs = reports.discover_reports(CONFIG, [FAMILY], START, END, 3, get)
        self.assertTrue(any(r.get("scope") == "public-card-only" for r in runs))
        self.assertEqual({d["url"] for d in docs}, {ROOT_URL + "/blob/main/" + DOC, FAMILY["sources"][0]})
        self.assertEqual(log.count(ROOT_URL), 1)

    def test_distinct_documents_and_verified_mirror(self):
        hub = ROOT_URL + "/blob/main/"
        cfg = {**CONFIG, "mirrors": {hub + "v1.pdf": FAMILY["sources"][0]}}
        docs, runs = scan([model(REPO, ["v1.pdf", DOC, "README.md"])], cfg=cfg,
            pages={ROOT_URL + "/raw/main/README.md":
                   "[paper](https://arxiv.org/abs/2609.27679) [Technical report](./" + DOC + ")"})
        merged = collect.merge_candidates(docs, [{"id": "old", "url": FAMILY["sources"][0]}])
        self.assertEqual(len(merged), 2)
        self.assertEqual([i["url"] for i in merged if not i["existingIds"]], [hub + DOC])

    def test_sibling_paper_in_same_github_project(self):
        project = "https://github.com/GioOtto/LightPFN/blob/main/"
        api = "https://api.github.com/repos/GioOtto/LightPFN/git/trees/main?recursive=1"
        tree = [{"type": "blob", "path": p} for p in ("paper/old.pdf", "paper/new.pdf", "paper/figures2/a.pdf")]
        docs, _ = scan([], [{"name": "LightPFN", "sources": [project + "paper/old.pdf"]}],
                       pages={api: json.dumps({"tree": tree})})
        self.assertEqual([d["url"] for d in docs], [project + "paper/old.pdf", project + "paper/new.pdf"])

    def test_index_requires_actual_report_links(self):
        url = "https://publisher.example/technical-reports"
        cfg = {**CONFIG, "indexes": [{"url": url, "path": "/technical-reports/"}]}
        docs, runs = scan([], cfg=cfg, pages={url: '<a href="/technical-reports/v2">Report</a>'})
        self.assertEqual(docs[0]["url"], url + "/v2")
        _, runs = scan([], cfg=cfg, pages={url: "unknown layout"})
        self.assertTrue(any(r["status"] == "failed" for r in runs))

    def test_only_a_full_run_advances_backfill(self):
        plan = daily.plan_window(END, {"channels": {"reports": "2026-12-22", "fulltext": "2026-12-22"},
                                      "backfills": {"reports": "2026-12-16"}}, {"reports", "fulltext"})
        self.assertEqual(plan["backfillChannels"], ["reports"])
        _, runs = scan([])
        def status(rows, since=str(START)):
            return daily.channel_status(plan, [{"runs": rows, "since": since, "until": str(END)}])["reports"]["status"]
        self.assertEqual(status(runs), "complete")
        self.assertEqual(status(runs, since="2026-10-01"), "incomplete")
        self.assertEqual(status(runs[-1:]), "incomplete")
        self.assertEqual(status(runs[:-1] + [{**runs[-1], "backfill": False}]), "incomplete")
        for reason in ("failed", "truncated"):
            self.assertEqual(status(runs + [{"status": reason, "channel": "reports"}]), "incomplete")

    def test_failed_card_keeps_file_lead_and_marks_gap(self):
        docs, runs = scan([model(REPO, [DOC, "README.md"])], pages={})
        self.assertEqual(len(docs), 1)
        self.assertTrue(any(r.get("status") == "failed" for r in runs))

    def test_old_paper_and_release_scope_separate(self):
        jobs = fetch_sources.family_jobs([FAMILY, {**FAMILY, "releasePages": [ROOT_URL, ROOT_URL]}])
        self.assertEqual([j["scope"] for j in jobs], ["known-paper-only", "release-page"])
        self.assertEqual(jobs[-1]["url"], ROOT_URL)

    def test_report_lead_visible_beyond_packet_limit(self):
        items = [{"open": True, "url": "https://example.org/regular"},
                 {"open": True, "url": ROOT_URL + "/blob/main/" + DOC, "reportLead": True}]
        packet = review_queue.review_packet(items, limit=1, backlog=0)
        self.assertEqual(packet["selected"], 1)
        self.assertEqual(packet["reportLeads"], [{"url": items[1]["url"]}])
        items[1]["screen"] = {"verdict": "needs-fulltext"}
        self.assertFalse(review_queue.review_packet(items)["reportLeads"])
        self.assertEqual(review_queue.review_packet(items, follow_up=True)["reportLeads"][0]["url"], items[1]["url"])

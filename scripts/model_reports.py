"""Find new report URLs independently of known model pages. Never treat a weight as a paper."""
import concurrent.futures
import json
import re
import time
from datetime import datetime
from html.parser import HTMLParser
from http.client import IncompleteRead
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

HUB = "https://huggingface.co"
LIST = HUB + "/api/models"
CONTEXT = re.compile(r"tabular|tabarena|beyondarena|tabpfn|tabicl|structured[-_ ]data|relational[-_ ]foundation", re.I)
REPORT = re.compile(r"report|paper|manuscript|preprint|whitepaper|technical|论文|技术报告", re.I)
ASSET = re.compile(r"(?:^|/)(?:assets?|plots?|fig(?:ure)?s?\d*|images?|licen[sc]e|slides?|posters?|appendix|supplement)(?:[._/-]|$)", re.I)
LINK = re.compile(r"\[([^\]\n]{1,120})\]\(\s*<?([^)\s>]+)")
ARXIV = re.compile(r"https?://arxiv\.org/(?:abs|pdf|html)/(\d{4}\.\d{4,5})")
FOUNDATION = re.compile(r"foundation[-_ ]model|tabarena|beyondarena|in[-_ ]context[-_ ]learning|tabular[-_ ](?:fm|pfn)", re.I)
TZ = ZoneInfo("Asia/Shanghai")


def get(url):
    for attempt in range(3):
        try:
            request = Request(url, headers={"User-Agent": "StructuredDataPaperLibrary/2.0 (public research index)"})
            with urlopen(request, timeout=25) as response:
                raw = response.read().decode("utf-8")
                link = re.search(r'<([^>]+)>;\s*rel="?next', response.headers.get("Link", ""))
                return raw, link[1] if link else None
        except (OSError, IncompleteRead) as err:
            if attempt == 2 or getattr(err, "code", None) in (400, 401, 403, 404):
                raise
            time.sleep(2 ** attempt)


def normalized(name):
    return re.sub(r"[^a-z0-9]", "", name.casefold())


def names(family):
    return [n.strip() for n in family.get("searchNames") or family["name"].split("/") if n.strip()]


def searches(config, families, backfill):
    # Also match ambiguous aliases locally in task feeds. Do not search the entire Hub for 'CORE'.
    terms = list(config["search"])
    if backfill:
        terms.extend(n for f in families if not f.get("needsContext") for n in names(f)
                     if re.fullmatch(r"[\w.-]{4,}", n, re.ASCII) and re.search(r"tab|icl|pfn|tfm|rfm|jev", n, re.I))
    for field, values in (("filter", config["tasks"]), ("search", terms), ("author", config["authors"])):
        for value in dict.fromkeys(values):
            params = [(field, value), ("sort", "lastModified"), ("direction", -1), ("limit", 200)]
            params.extend(("expand", key) for key in ("lastModified", "siblings", "gated", "tags"))
            yield LIST + "?" + urlencode(params)


def scan(url, since, until, max_pages, request):
    run = {"source": url, "channel": "reports", "status": "complete", "pages": 0, "matched": 0}
    models, visited = {}, set()
    try:
        while url:
            if url in visited or not url.startswith(LIST + "?") or len(visited) >= max_pages:
                run.update(status="truncated", error="列表尚有下一页，检查分页或扩大 --max-pages")
                break
            visited.add(url)
            body, url = request(url)
            rows = json.loads(body)
            if not isinstance(rows, list):
                raise ValueError("无法识别模型列表")
            run["pages"] += 1
            for row in rows:
                when = datetime.fromisoformat(row["lastModified"].replace("Z", "+00:00")).astimezone(TZ).date()
                if when < since:  # descending lastModified
                    url = None
                elif when <= until:
                    if not isinstance(row.get("siblings"), list):
                        raise ValueError("返回结果缺文件列表")
                    models[row["id"]] = row
        run["matched"] = len(models)
    except Exception as err:
        run.update(status="failed", error=str(err)[:280])
    return models, run


class PublicLinks(HTMLParser):
    """Read links in the public-facing model card. Do not request access to restricted files."""
    def __init__(self):
        super().__init__()
        self.links, self.href, self.label = [], None, []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.href, self.label = dict(attrs).get("href"), []

    def handle_data(self, value):
        if self.href:
            self.label.append(value)

    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            self.links.append((" ".join(self.label).strip(), self.href))
            self.href = None


def report_links(model, readme, public=False):
    repo = HUB + "/" + model["id"]
    paths = {s["rfilename"] for s in model["siblings"]}
    links = {}
    for path in sorted(paths):
        if path.lower().endswith(".pdf") and (not ASSET.search(path) or REPORT.search(path.split("/")[-1])):
            links[repo + "/blob/main/" + quote(path)] = path
    page = PublicLinks()
    page.feed(readme)
    pairs = page.links if public else LINK.findall(readme) + page.links
    for label, href in pairs:
        if not (REPORT.search(label) or REPORT.search(href) or ARXIV.match(href) or
                (CONTEXT.search(label) and ".pdf" in href.lower())):
            continue
        if href.startswith(("#", "mailto:")):
            continue
        url = urljoin(repo + "/blob/main/", href).split("#")[0]
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.username or not parts.hostname or parts.hostname == "img.shields.io":
            continue
        if match := ARXIV.match(url):
            url = "https://arxiv.org/abs/" + match[1]
        elif parts.hostname == "huggingface.co":
            if not parts.path.lower().endswith((".pdf", ".html")) or ASSET.search(parts.path):
                continue
            url = url.replace("/resolve/", "/blob/").split("?")[0]
            if url.startswith(repo + "/blob/main/") and url not in links:
                continue  # stale relative link or an illustration absent from the file list
            head = re.sub(r"/blob/[0-9a-f]{40}/", "/blob/main/", url)
            if head in links:
                continue
        elif not (parts.path.lower().endswith(".pdf") or REPORT.search(label)):
            continue
        links[url] = label
    return links


def discover_reports(config, families, since, until, max_pages, request=get):
    """Queue documents only. Repository timestamps are discovery evidence, not paper dates."""
    backfill = (until - since).days >= 28
    queries = list(searches(config, families, backfill))
    models, runs, leads = {}, [], {}
    aliases = [(normalized(n), f["name"], f.get("needsContext")) for f in families for n in names(f)
               if len(normalized(n)) >= 4]
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        for rows, run in pool.map(lambda url: scan(url, since, until, max_pages, request), queries):
            models.update(rows)
            runs.append(run)
        targets = []
        for key, model in sorted(models.items()):
            path = key.split("/")[-1]
            files = [s["rfilename"] for s in model["siblings"]]
            pdfs = [p.rsplit("/", 1)[-1] for p in files if p.lower().endswith(".pdf")]
            text = " ".join([path, *(model.get("tags") or []), *pdfs])
            context = bool(CONTEXT.search(text))
            stems = [normalized(name) for name in [path, *pdfs]]
            matches = sorted({name for token, name, needs in aliases
                              if (context or not needs) and any(stem.startswith(token) or len(token) >= 5 and token in stem
                                                               for stem in stems)})
            if not context and not matches:
                continue
            # A release can be a single PDF with no card. Generic task tags alone are weak evidence.
            strong = bool(matches or FOUNDATION.search(text) or any(CONTEXT.search(p) for p in pdfs))
            if strong or any(REPORT.search(p) for p in pdfs):
                targets.append((model, matches, "README.md" in files, strong))

        def inspect(target):
            model, matches, read_card, strong = target
            repo = HUB + "/" + model["id"]
            run = {"source": repo, "channel": "reports", "status": "complete", "families": matches,
                   "repoModified": model["lastModified"], "readme": read_card}
            text, public = "", bool(model.get("gated"))
            if read_card:
                try:
                    if not public:
                        try:
                            text, _ = request(repo + "/raw/main/README.md")
                        except HTTPError as err:
                            if err.code not in (401, 403):
                                raise
                            public = True
                    if public:
                        text, _ = request(repo)
                        run["scope"] = "public-card-only"
                        if model["id"] not in text:
                            raise ValueError("公开模型卡不可核实")
                except Exception as err:
                    run.update(status="failed", error=str(err)[:280])
            run["documents"] = report_links(model, text, public)
            if not strong and not FOUNDATION.search(text):
                run["scope"] = "task-file-lead"
            return run

        for run in pool.map(inspect, targets):
            runs.append(run)
            if run.get("scope") == "task-file-lead":
                continue  # keep task-only PDFs in the audit, not in the paper queue
            for url, label in run["documents"].items():
                # Multiple papers may share the same repository. Never use the repository as a merge key.
                item = leads.setdefault(url, {"url": url, "sources": [url], "discoveredVia": [], "reportLead": True,
                                              "retrievalEvidence": []})
                item["discoveredVia"].append(run["source"])
                item["retrievalEvidence"].append(run["source"].rsplit("/", 1)[-1] + " · " + label)
    # A GitHub link to last year's PDF cannot reveal a new sibling paper.
    directories = {(m[1], m[2]) for f in families for source in f["sources"]
                   if (m := re.fullmatch(r"https://github\.com/([\w.-]+/[\w.-]+)/blob/(main|master)/[^?#]+\.pdf", source, re.I))}
    for project, branch in sorted(directories):
        url = f"https://api.github.com/repos/{project}/git/trees/{branch}?recursive=1"
        run = {"source": url, "channel": "reports", "status": "complete"}
        try:
            tree = json.loads(request(url)[0])
            if tree.get("truncated"):
                run.update(status="truncated", error="GitHub 文件树不完整")
            paths = [f["path"] for f in tree["tree"] if f["type"] == "blob" and f["path"].lower().endswith(".pdf")
                     and REPORT.search(f["path"]) and not ASSET.search(f["path"])]
            run["documents"] = []
            for path in paths:
                link = f"https://github.com/{project}/blob/{branch}/{quote(path)}"
                run["documents"].append(link)
                leads.setdefault(link, {"url": link, "sources": [link], "discoveredVia": [], "reportLead": True})
                leads[link]["discoveredVia"].append(url)
        except Exception as err:
            run.update(status="failed", error=str(err)[:280])
        runs.append(run)
    for index in config.get("indexes", []):
        base = index["url"]
        run = {"source": base, "channel": "reports", "status": "complete"}
        try:
            body, _ = request(base)
            urls = {urljoin(base, path).split("?")[0].split("#")[0] for path in re.findall(r'href=["\x27]([^"\x27]+)', body)}
            links = sorted(u for u in urls if u.startswith("https://" + urlsplit(base).netloc + index["path"])
                           and u.rstrip("/") != base.rstrip("/"))
            if not links:
                raise ValueError("发布目录未解析到报告链接")
            run["documents"] = links
            for url in links:
                leads.setdefault(url, {"url": url, "sources": [url], "discoveredVia": [], "reportLead": True})
                leads[url]["discoveredVia"].append(base)
        except Exception as err:
            run.update(status="failed", error=str(err)[:280])
        runs.append(run)
    # Use only manually verified mirrors. A repository, family or filename alone is not identity.
    for item in leads.values():
        if canonical := config.get("mirrors", {}).get(item["url"]):
            item["sources"].append(canonical)
    runs.append({"source": "hub-window", "channel": "reports", "status": "complete",
                 "repositories": len(models), "inspected": len(targets), "familyCount": len(families),
                 "documents": len(leads), "backfill": backfill})
    return list(leads.values()), runs

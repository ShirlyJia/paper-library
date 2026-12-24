"""Deliver published briefings to the locally configured Feishu topic group via lark-cli.

Private destination and receipts stay under ignored work/notifications/. A completed
research run is independent of delivery: failed deliveries are retried, not recollected.
"""
import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "work/notifications/feishu.json"
SITE = "https://shirlyjia.github.io/paper-library/"
BEIJING = ZoneInfo("Asia/Shanghai")


def is_workday():
    return datetime.now(BEIJING).weekday() < 5


def read_json(path):
    return json.loads(path.read_text())


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    temp.chmod(0o600)
    os.replace(temp, path)


class DeliveryError(RuntimeError):
    def __init__(self, message, uncertain=False):
        super().__init__(message)
        self.uncertain = uncertain


def cli(args, identity, *, config_dir=None):
    executable = shutil.which("lark-cli") or str(Path.home() / ".local/bin/lark-cli")
    env = {**os.environ, "LARKSUITE_CLI_NO_UPDATE_NOTIFIER": "1", "LARKSUITE_CLI_NO_SKILLS_NOTIFIER": "1"}
    if config_dir is not None:
        if not config_dir.is_dir():
            raise ValueError("找不到飞书 CLI 的项目配置目录")
        env["LARKSUITE_CLI_CONFIG_DIR"] = str(config_dir)
    try:
        result = subprocess.run([executable, *args, "--as", identity, "--format", "json"],
                                cwd=ROOT, env=env, text=True, capture_output=True, timeout=55)
    except subprocess.TimeoutExpired as error:
        raise DeliveryError("飞书请求超时，发送结果需回查", uncertain=True) from error
    try:
        envelope = json.loads(result.stdout if result.returncode == 0 else result.stderr)
    except ValueError as error:
        raise DeliveryError("飞书 CLI 返回格式异常，发送结果需回查", uncertain=True) from error
    if envelope.get("ok") is not True:
        info = envelope.get("error", {})
        definite = info.get("type") in {"authentication", "authorization", "validation", "confirmation"}
        raise DeliveryError(f"飞书 CLI：{info.get('type', 'unknown')} / {info.get('message', '请求失败')}", uncertain=not definite)
    return envelope["data"]


def delivery_client(config, config_path):
    identity = config.get("identity")
    if identity not in {"user", "bot"}:
        raise ValueError("飞书配置 identity 必须为 user 或 bot")
    if config.get("botOpenId") and identity != "bot":
        raise ValueError("飞书专用机器人配置须使用应用身份")
    directory = config.get("cliConfigDir")
    if directory:
        return partial(cli, identity=identity, config_dir=(config_path.parent / directory).resolve())
    return partial(cli, identity=identity)


def resolve_chat(config, config_path, request):
    if expected_bot := config.get("botOpenId"):
        result = request(["api", "GET", "/open-apis/bot/v3/info"])
        bot = result.get("bot", result)
        if bot.get("open_id") != expected_bot or bot.get("activate_status") != 2:
            raise ValueError("飞书 CLI 当前机器人与本机小报配置不符，停止发送")
    if not config.get("chatId"):
        data = request(["im", "+chat-search", "--query", config["chatName"], "--chat-modes", "topic",
                        "--disable-search-by-user", "--page-size", "100"])
        matches = [c for c in (data.get("chats") or []) if c.get("name") == config["chatName"]]
        if len(matches) != 1 or data.get("has_more"):
            raise ValueError("未找到唯一匹配的话题群；请核对登录身份、群成员资格或在本机配置已核实的 chatId")
        config["chatId"] = matches[0]["chat_id"]
    chat = request(["im", "chats", "get", "--params", json.dumps({"chat_id": config["chatId"]})])
    if chat.get("name") != config["chatName"] or chat.get("chat_mode") != "topic" or chat.get("chat_status") != "normal":
        raise ValueError("群名称、话题模式或状态与授权目标不符，停止发送")
    save_json(config_path, config)
    return config["chatId"]


def check_index(body, groups):
    """Require one linked row in the right section for each paper or family release."""
    headings = {"## 按方向浏览": "included", "## 论文更正": "corrected", "## 模型家族动态": "releases"}
    rows = {kind: [] for kind in headings.values()}
    section = None
    for line in body.splitlines():
        if line.startswith("## "):
            section = headings.get(line.strip())
        elif section and line.startswith("- "):
            rows[section].append(line)
    for kind, lines in rows.items():
        papers = groups.get(kind, [])
        links = {f"]({p['url']})" for p in papers}
        seen = []
        for row in lines:
            matches = [link for link in links if link in row]
            if len(matches) != 1:
                raise ValueError("方向清单、更正和模型家族动态须逐项链接各自原文")
            seen.extend(matches)
        if len(seen) != len(papers) or set(seen) != links:
            raise ValueError("方向清单、更正或模型家族动态与本期实际收录不一致")


def with_site_link(body):
    """Use the same public footer when preparing and verifying archived messages."""
    if any(line.startswith("访问站点：") and SITE in line for line in body.splitlines()):
        return body
    return body + f"\n\n访问站点：{SITE}"


def prepare(run_dir, root=ROOT):
    review = read_json(run_dir / "review.json")
    reviewed = set(review["decisions"]["included"] + review["decisions"]["corrected"])
    # Legacy receipts used the entire review. Freeze each new edition's selection at generation time.
    publication = review.get("publication", {})
    paper_ids = set(publication.get("briefingPaperIds", reviewed))
    release_ids = set(publication.get("familyReleaseIds", []))
    changed = sorted(paper_ids | release_ids)
    full_index = publication.get("coverage") == "all-papers"
    if release_ids and (not full_index or release_ids & paper_ids):
        raise ValueError("模型家族动态须单独核验，不得重复计为论文")
    if not full_index and not set(changed) <= reviewed:
        raise ValueError("小报论文超出本期已审核的新增与更正范围")
    if not changed and (not full_index or not reviewed):
        return None
    catalogue = read_json(root / "data/papers.json")
    papers = {p["id"]: p for p in catalogue["papers"]}
    archive_path = root / "research/withheld-papers.json"
    archived = {e["paper"]["id"]: e["paper"] for e in read_json(archive_path)["papers"]} if archive_path.exists() else {}
    known = {**archived, **papers}
    if full_index:
        from apply_review import day_additions, day_family_releases, is_briefing_paper
        if (reviewed | set(changed)) - known.keys():
            raise ValueError("本期审核记录含有无法核对的论文 ID")
        added = {i for i in review["decisions"]["included"] if is_briefing_paper(known[i])}
        receipt_path = run_dir / "feishu-delivery.json"
        receipt = read_json(receipt_path) if receipt_path.is_file() else {}
        today = day_additions(catalogue, review["date"])
        delivered = (receipt.get("status") == "verified" and set(receipt.get("paperIds", [])) == paper_ids
                     and set(receipt.get("familyReleaseIds", [])) == release_ids)
        if delivered:
            # A delivered edition keeps its snapshot if a later run adds more papers that day.
            added.update(i for i in paper_ids if i not in review["decisions"]["corrected"] or i in today
                         or known[i].get("addedAt") == review["date"])
        else:
            added.update(today)
        corrected = {i for i in review["decisions"]["corrected"] if i not in added and is_briefing_paper(known[i])}
        groups = {"included": [known[i] for i in added], "corrected": [known[i] for i in corrected]}
        if paper_ids != added | corrected:
            raise ValueError("投递清单未与本期全部论文对齐")
        if release_ids:
            if not delivered and release_ids != day_family_releases(root, catalogue, review["date"]).keys():
                raise ValueError("模型家族动态与当日已审核的发布记录不一致")
            groups["releases"] = [known[i] for i in release_ids]
    if not changed:
        return None
    if review.get("publication", {}).get("published") is not True:
        raise ValueError("尚未完成上线核验，不发送群小报")
    path = (root / review["briefing"]).resolve()
    if path.parent != run_dir.resolve() or path.name != "briefing.md":
        raise ValueError("只允许发送本次运行目录的 briefing.md")
    content = path.read_bytes()
    expected = review.get("publication", {}).get("briefingSha256")
    if expected and hashlib.sha256(content).hexdigest() != expected:
        raise ValueError("小报生成后正文已变化，请从审核稿重新生成并核对，不投递改写稿")
    body = content.decode().strip()
    title = f"结构化数据研究小报｜{review['date']}"
    if not body.startswith(f"# {title}\n"):
        raise ValueError("小报标题日期与运行记录不一致")
    if re.search(r"file://|/Users/|work/collection/|<at\b|!\[", body):
        raise ValueError("小报含本机路径、提及或图片，须先整理为公开文字和链接")
    withdrawn = [key for key in changed if key not in papers and key in archived]
    if full_index:
        check_index(body, groups)
    for paper_id in changed:
        if paper_id not in known or known[paper_id]["url"] not in body:
            raise ValueError(f"小报未覆盖已发布论文：{paper_id}")
    body = with_site_link(body)
    if len(body.encode()) > 28000:
        raise ValueError("小报超过单条消息预算，请缩短文字后重试")
    return {"date": review["date"], "title": title, "body": body, "ids": changed,
            "paperIds": sorted(paper_ids), "familyReleaseIds": sorted(release_ids),
            "papers": {key: known[key] for key in changed}, "withdrawnIds": withdrawn}


def verify_live(prepared):
    request = Request(SITE + "data/papers.json", headers={"Cache-Control": "no-cache", "User-Agent": "paper-library-briefing/1.0"})
    with urlopen(request, timeout=40) as response:
        live = {p["id"]: p for p in json.load(response)["papers"]}
    if any(live.get(key) != paper for key, paper in prepared["papers"].items()):
        raise ValueError("本次论文的线上数据尚未与本地一致，暂不发送")


def normalized(content):
    # The CLI renders rich posts as Markdown; heading levels/whitespace can change.
    return re.sub(r"[\s#*`]+", "", content)


def matches(message, prepared):
    content = message.get("content", "")
    return (not message.get("deleted") and isinstance(content, str)
            and normalized(prepared["body"]) in normalized(content))


def verify_message(message_id, prepared, request):
    data = request(["im", "+messages-mget", "--message-ids", message_id, "--no-reactions"])
    if not any(m.get("message_id") == message_id and matches(m, prepared) for m in data.get("messages", [])):
        raise DeliveryError("已取得消息 ID，但回读内容尚未核对通过；保留回执，重试只读回消息")


def recover_uncertain(receipt, prepared, config, request):
    args = ["im", "+chat-messages-list", "--chat-id", config["chatId"], "--start", receipt["attemptedAt"],
            "--page-size", "50", "--no-reactions"]
    for _ in range(20):
        page = request(args)
        found = [m for m in page.get("messages", []) if matches(m, prepared)]
        if found:
            return found[0]["message_id"]
        if not page.get("has_more"):
            return None
        args = args[:args.index("--page-token")] if "--page-token" in args else args
        args += ["--page-token", page["page_token"]]
    raise DeliveryError("发送记录回查未翻完，保留不确定状态，避免重复发送")


def deliver(run_dir, config, config_path=CONFIG, root=ROOT, dry_run=False):
    if not dry_run and not is_workday():
        return {"status": "weekend-skipped"}
    prepared = prepare(run_dir, root)
    if not prepared:
        return {"status": "no-changes"}
    if dry_run:
        return {"status": "preview", "target": config["chatName"], "identity": config["identity"], "body": prepared["body"]}
    request = delivery_client(config, config_path)
    resolved = not config.get("chatId")
    chat_id = resolve_chat(config, config_path, request) if resolved else config["chatId"]
    key = str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([chat_id, prepared["date"], prepared["ids"]], ensure_ascii=False)))
    path = root / "work/notifications/receipts" / f"{key}.json"
    digest = hashlib.sha256(prepared["body"].encode()).hexdigest()
    prior_path = run_dir / "feishu-delivery.json"
    earlier_receipts = [prior_path] if prior_path.exists() else sorted(run_dir.parent.glob("*/feishu-delivery.json"))
    for earlier_path in earlier_receipts:
        prior = read_json(earlier_path)
        if earlier_path != prior_path and (prior.get("date"), prior.get("chatId")) != (prepared["date"], chat_id):
            continue
        if prior.get("messageId") and prior.get("idempotencyKey") != key:
            raise ValueError("本次小报已有已发消息，论文清单已变化；须更正原消息并回读更新回执，不会另发重复话题")
    stored_receipt = None
    if path.exists():
        stored_receipt = read_json(path)
        if not isinstance(stored_receipt, dict):
            raise ValueError("小报回执格式无效，须核对已有消息")
    receipt = stored_receipt.copy() if stored_receipt is not None else {
        "status": "pending", "idempotencyKey": key, "bodySha256": digest,
    }
    if receipt["bodySha256"] != digest:
        raise ValueError("同一日期和论文清单的小报正文已变化，请核对已发消息；不会另发重复话题")
    if receipt["status"] == "verified":
        return {"status": "already-sent", "messageId": receipt["messageId"]}
    if prepared.get("withdrawnIds"):
        raise ValueError("待发送小报含已撤下论文，请先核对并更新内容；不会补发旧版")
    if not resolved:
        resolve_chat(config, config_path, request)
    verify_live(prepared)
    if not is_workday():
        return {"status": "weekend-skipped"}
    receipt.update(runDirectory=str(run_dir.relative_to(root)), date=prepared["date"], paperIds=prepared["paperIds"], chatId=chat_id)
    if prepared["familyReleaseIds"]:
        receipt["familyReleaseIds"] = prepared["familyReleaseIds"]
    if receipt["status"] in {"sending", "uncertain"} and not receipt.get("messageId"):
        found = recover_uncertain(receipt, prepared, config, request)
        if found:
            receipt.update(messageId=found, status="sent")
            save_json(path, receipt)
        elif (datetime.now(timezone.utc) - datetime.fromisoformat(receipt["attemptedAt"])).total_seconds() >= 3000:
            raise DeliveryError("旧发送结果仍不确定，已超过安全重试窗口；需人工核对群历史，禁止盲目补发")
    if not receipt.get("messageId"):
        if not is_workday():
            return {"status": "weekend-skipped"}
        if receipt["status"] not in {"sending", "uncertain"}:
            receipt["attemptedAt"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        receipt["status"] = "sending"
        save_json(path, receipt)
        if not is_workday():
            # The attempt was recorded, but no request left this process.
            if stored_receipt is None:
                path.unlink()
            else:
                save_json(path, stored_receipt)
            return {"status": "weekend-skipped"}
        try:
            result = request(["im", "+messages-send", "--chat-id", chat_id, "--markdown", prepared["body"],
                              "--idempotency-key", key])
            if not result.get("message_id"):
                raise DeliveryError("发送响应缺少消息 ID，需回查", uncertain=True)
            receipt.update(status="sent", messageId=result["message_id"])
        except DeliveryError as error:
            receipt.update(status="uncertain" if error.uncertain else "failed")
            save_json(path, receipt)
            raise
        save_json(path, receipt)
    verify_message(receipt["messageId"], prepared, request)
    receipt.update(status="verified", verifiedAt=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    save_json(path, receipt)
    save_json(run_dir / "feishu-delivery.json", receipt)
    return {"status": "sent-and-verified", "messageId": receipt["messageId"]}


def send_pending(config_path=CONFIG, root=ROOT, run_dir=None, dry_run=False):
    if not dry_run and not is_workday():
        return [{"status": "weekend-skipped"}]
    if not config_path.exists():
        return [{"status": "not-configured"}]
    lock = config_path.parent / "delivery.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    results = []
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        config = read_json(config_path)
        if not config.get("enabled"):
            return [{"status": "disabled"}]
        # Explicit activation date prevents an initial setup from flooding a group with history.
        since = config["notBefore"]
        datetime.strptime(since, "%Y-%m-%d")
        paths = [run_dir / "review.json"] if run_dir else sorted((root / "work/collection/daily").glob("*/*/review.json"))
        for path in paths:
            if not dry_run and not is_workday():
                results.append({"status": "weekend-skipped"})
                break
            try:
                review = read_json(path)
                if review["date"] < since:
                    continue
                if not run_dir and review.get("publication", {}).get("published") is not True:
                    continue
                result = deliver(path.parent, config, config_path, root, dry_run)
            except (DeliveryError, ValueError, OSError, KeyError, TypeError, AttributeError) as error:
                if run_dir is not None:
                    raise
                results.append({"status": "failed", "runDirectory": str(path.parent.relative_to(root)), "error": str(error)})
                continue
            results.append(result)
            if result["status"] == "weekend-skipped":
                break
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, help="One completed run; omit to retry pending published runs")
    parser.add_argument("--dry-run", action="store_true", help="Preview without accessing Feishu or sending")
    args = parser.parse_args()
    try:
        results = send_pending(run_dir=args.run.resolve() if args.run else None, dry_run=args.dry_run)
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 1 if any(item["status"] == "failed" for item in results) else 0
    except (DeliveryError, ValueError, OSError, KeyError, TypeError, AttributeError) as error:
        print(f"飞书小报待发送：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

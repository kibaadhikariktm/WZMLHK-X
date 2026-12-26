"""Build a bounded-size completion list from durable upload receipts."""
from html import escape
from time import time

from ..ext_utils.status_utils import get_readable_file_size, get_readable_time


def summary(job):
    user = "@" + job["username"] if job.get("username") else str(job["user_id"])
    mode = {"telegram": "Leech", "rclone": "RClone", "gdrive": "GDrive"}[job["kind"]]
    return (
        f"<b>[ MONARCH // CLOUD ]</b>\n<b>AUTO CYCLE COMPLETE</b>\n<b>{escape(job['name'][:200])}</b>"
        f"\n├ <b>SIZE</b>  {get_readable_file_size(job['completed_bytes'])}"
        f"\n├ <b>RUN</b>  {get_readable_time(job.get('finished_at', time()) - job['created'])}"
        f"\n├ <b>MODE</b>  #qBit → #{mode} · #AutoCycle"
        f"\n├ <b>FILES</b>  {len(job['done'])}/{job['total_files']}"
        f"\n└ <b>Task By</b>  {escape(user)}"
    )


def file_line(job, row, number):
    key = row["_id"].split(":")
    if key[1] == "dir" or (key[1] == "tg" and key[-1] != "0"):
        return None
    # Pre-upgrade receipts have IDs but no stored filenames.
    name = row.get("name") or row.get("destination", "").rsplit("/", 1)[-1]
    label = escape((name or f"File {int(key[2]) + 1}")[:255])
    link = row.get("link")
    if key[1] == "tg" and str(row["chat"]).startswith("-100"):
        topic = job["destinations"][0].get("topic")
        prefix = f"{topic}/" if topic else ""
        link = f"https://t.me/c/{str(row['chat'])[4:]}/{prefix}{row['message_id']}"
    elif key[1] == "gd":
        link = f"https://drive.google.com/open?id={row['remote_id']}"
    if link:
        label = f'<a href="{escape(link)}">{label}</a>'
    return f"\n<b>{number}.</b> {label}"


async def completion_pages(job, receipts):
    page = summary(job) + "\n\n// <b>FILES LIST</b>"
    count = page_count = 0
    cursor = receipts.find({"job": job["_id"], "state": "confirmed",
                            "_id": {"$regex": "^" + job["_id"] + ":"}}).sort(
        [("file_index", 1), ("part", 1), ("_id", 1)]
    ).batch_size(50)
    async for row in cursor:
        line = file_line(job, row, count + 1)
        if not line:
            continue
        if len((page + line).encode()) > 3900 or page_count >= 40:
            yield page
            page_count = 0
            page = "<b>[ MONARCH // CLOUD ]</b>\n<b>FILES LIST · CONTINUED</b>"
        page += line
        count += 1
        page_count += 1
    if count < len(job["done"]):
        page += "\n⚠️ Some entries are unavailable."
    yield page

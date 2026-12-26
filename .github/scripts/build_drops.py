#!/usr/bin/env python3
"""Rebuild drops.json for Bekam from the Supabase prices table.

Design notes
------------
* The database keeps one current row per product/branch and no price history,
  so a "drop" can only be detected by comparing today's prices with the prices
  this job saw on its previous run (the snapshot in the Actions cache).
* Nothing is committed unless at least one price actually fell since the last
  run. A stale scrape (no observation today) is a hard failure, never a commit.
* The job is idempotent: if drops.json already has a commit dated today
  (Africa/Cairo), it saves the snapshot and exits without publishing, so a
  second daily runner (the Muse task) can coexist.

Environment
-----------
DRY_RUN=1            compute and print, never write or commit
SKIP_TODAY_CHECK=1   ignore an existing commit for today (test branches only)
SUPABASE_URL / SUPABASE_ANON_KEY   optional overrides; by default both are read
                                   from index.html, where they are already public
SNAPSHOT_FILE        default .drops-snapshot.json
"""

import json
import os
import re
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    CAIRO = ZoneInfo("Africa/Cairo")
except Exception:  # pragma: no cover
    CAIRO = timezone(timedelta(hours=2))

PAGE = 1000
SELECT = (
    "select=product_id,branch_id,price,unit_price,unit_basis,source_type,"
    "observed_at,published_at,products(name,brand,image_url),"
    "branches(name,chains(name))"
    "&source_type=eq.chain_online&order=branch_id.asc,product_id.asc"
)


def log(msg):
    print(msg, flush=True)


def fail(msg):
    print("::error::" + msg, flush=True)
    sys.exit(1)


def warn(msg):
    print("::warning::" + msg, flush=True)


def read_supabase_config():
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_ANON_KEY")
    if url and key:
        return url.rstrip("/"), key
    with open("index.html", encoding="utf-8") as fh:
        html = fh.read()
    m_url = re.search(r"https://([a-z0-9]+)\.supabase\.co", html)
    m_key = re.search(r"eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}", html)
    if not m_url or not m_key:
        fail("could not read the Supabase URL/key from index.html")
    return "https://" + m_url.group(0).split("//")[1], m_key.group(0)


def fetch_prices(url, key):
    rows, offset = [], 0
    while True:
        req = urllib.request.Request(
            url + "/rest/v1/prices?" + SELECT,
            headers={
                "apikey": key,
                "Authorization": "Bearer " + key,
                "Range": "%d-%d" % (offset, offset + PAGE - 1),
                "Range-Unit": "items",
                "Accept": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            page = json.loads(resp.read().decode("utf-8"))
        if not isinstance(page, list):
            fail("unexpected Supabase response: %r" % (page,))
        rows.extend(page)
        if len(page) < PAGE:
            return rows
        offset += PAGE
        if offset > 60000:
            fail("pagination runaway")


def key_of(row):
    return "%s|%s" % (row["product_id"], row["branch_id"])


def parse_ts(value):
    """Parse Postgres/Supabase timestamps on any Python 3.9+ (fraction digits vary)."""
    if not value:
        return None
    value = str(value).strip().replace("Z", "+00:00")
    value = re.sub(r"^(\d{4}-\d{2}-\d{2}) ", r"\1T", value)
    value = re.sub(r"([+-]\d{2})$", r"\1:00", value)
    m = re.match(r"^(.*?\.)(\d+)(.*)$", value)
    if m:
        value = m.group(1) + (m.group(2) + "000000")[:6] + m.group(3)
    return datetime.fromisoformat(value)


def cairo_date(dt):
    return dt.astimezone(CAIRO).date()


def git(*args, check=True):
    res = subprocess.run(["git"] + list(args), capture_output=True, text=True)
    if check and res.returncode != 0:
        fail("git %s failed: %s" % (" ".join(args), (res.stderr or res.stdout).strip()))
    return res


def last_publish_date(ref=None):
    args = ["log", "-1", "--format=%H %ct"]
    if ref:
        args.append(ref)
    res = git(*(args + ["--", "drops.json"]), check=False)
    out = (res.stdout or "").strip()
    if res.returncode != 0 or not out:
        return None, None
    sha, ts = out.split()
    dt = datetime.fromtimestamp(int(ts), tz=timezone.utc)
    return sha, dt


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default


def main():
    today = datetime.now(tz=CAIRO).date()
    dry_run = os.environ.get("DRY_RUN") == "1"
    skip_today_check = os.environ.get("SKIP_TODAY_CHECK") == "1"
    snapshot_path = os.environ.get("SNAPSHOT_FILE", ".drops-snapshot.json")

    url, key = read_supabase_config()
    rows = fetch_prices(url, key)
    if not rows:
        fail("Supabase returned no chain_online prices; refusing to publish")

    newest = max((parse_ts(r["observed_at"]) for r in rows if r.get("observed_at")), default=None)
    if newest is None:
        fail("no observed_at timestamps in the prices table; refusing to publish")
    if cairo_date(newest) < today:
        fail(
            "the scrape has not run today: newest observation is %s (Cairo %s), today is %s. "
            "Not publishing and not saving a snapshot."
            % (newest.isoformat(), cairo_date(newest), today)
        )

    snapshot = {
        "taken_at": datetime.now(tz=timezone.utc).isoformat(),
        "today_cairo": str(today),
        "prices": {
            key_of(r): {
                "price": r["price"],
                "unit_price": r.get("unit_price"),
                "unit_basis": r.get("unit_basis"),
                "source_type": r.get("source_type"),
                "observed_at": r.get("observed_at"),
                "published_at": r.get("published_at"),
            }
            for r in rows
        },
    }
    log("fetched %d chain_online prices; newest observation %s" % (len(rows), newest.isoformat()))

    branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    git("fetch", "--quiet", "origin", branch, check=False)
    sha, published_at = last_publish_date("origin/" + branch)
    if not (sha and published_at):
        sha, published_at = last_publish_date()
    if sha and published_at and cairo_date(published_at) == today and not skip_today_check:
        log(
            "drops.json already has a commit for today (%s at %s Cairo) — nothing to do; "
            "snapshot still refreshed." % (sha[:8], published_at.astimezone(CAIRO).isoformat())
        )
        save_snapshot(snapshot, snapshot_path, dry_run)
        return

    previous = load_json(snapshot_path, None)
    if not previous or not previous.get("prices"):
        warn(
            "no baseline snapshot (first run, or the Actions cache was evicted): "
            "saved today's prices as the baseline and published nothing."
        )
        save_snapshot(snapshot, snapshot_path, dry_run)
        return

    prev_prices = previous["prices"]
    current = snapshot["prices"]
    new_drops, counts = [], {}
    for k, cur in current.items():
        old = prev_prices.get(k)
        if not old:
            continue
        try:
            cur_price, old_price = float(cur["price"]), float(old["price"])
        except (TypeError, ValueError):
            continue
        if cur_price == old_price:
            continue
        row = next(r for r in rows if key_of(r) == k)
        chain = ((row.get("branches") or {}).get("chains") or {}).get("name") or ""
        bucket = counts.setdefault(chain, {"chain": chain, "source_type": "chain_online", "up": 0, "down": 0})
        if cur_price < old_price:
            bucket["down"] += 1
            # dropped_at = when this job first saw the new price (today's scrape time),
            # not the row's published_at, which stays put when a price changes.
            dropped_at = cur.get("observed_at")
            new_drops.append(
                {
                    "product_id": row["product_id"],
                    "product_name": (row.get("products") or {}).get("name") or "",
                    "brand": (row.get("products") or {}).get("brand") or "",
                    "image_url": (row.get("products") or {}).get("image_url") or "",
                    "chain_name": chain,
                    "branch_name": (row.get("branches") or {}).get("name") or "",
                    "source_type": "chain_online",
                    "price": round(cur_price, 2),
                    "prev_price": round(old_price, 2),
                    "delta": round(old_price - cur_price, 2),
                    "unit_price": cur.get("unit_price"),
                    "unit_basis": cur.get("unit_basis"),
                    "observed_at": cur.get("observed_at"),
                    "prev_observed_at": old.get("observed_at"),
                    "dropped_at": dropped_at,
                    "age_days": 0,
                }
            )
        else:
            bucket["up"] += 1

    existing = load_json("drops.json", {"drops": []})
    kept = []
    for item in existing.get("drops", []):
        ts = parse_ts(item.get("dropped_at"))
        if not ts:
            continue
        age = (today - cairo_date(ts)).days
        if 0 <= age <= 7:
            item["age_days"] = age
            kept.append(item)

    merged = {(d["product_id"], d["branch_name"], d["chain_name"]): d for d in kept}
    for d in new_drops:
        merged[(d["product_id"], d["branch_name"], d["chain_name"])] = d
    drops = sorted(merged.values(), key=lambda d: (d["age_days"], -d["delta"]))
    for d in drops:
        d["age_days"] = (today - cairo_date(parse_ts(d["dropped_at"]))).days
    drops = [d for d in drops if 0 <= d["age_days"] <= 7]

    payload = {
        "generated_at": datetime.now(tz=timezone.utc).isoformat(),
        "today_cairo": str(today),
        "today_counts": sorted(counts.values(), key=lambda c: c["chain"]),
        "drops_today": sum(1 for d in drops if d["age_days"] == 0),
        "drops_week": len(drops),
        "drops": drops,
    }

    if not new_drops:
        changed = sum(c["up"] + c["down"] for c in counts.values())
        log(
            "no price fell since the last run (%d prices compared, %d changed and all higher) "
            "— not publishing" % (len(current), changed)
        )
        save_snapshot(snapshot, snapshot_path, dry_run)
        return

    log("new drops: %d; week list: %d; chains touched: %s"
        % (len(new_drops), len(drops), ", ".join(sorted(counts))))

    if dry_run:
        log("DRY_RUN: would write drops.json with %d entries; not committing" % len(drops))
        log(json.dumps({k: payload[k] for k in ("generated_at", "today_cairo", "today_counts", "drops_today", "drops_week")}, ensure_ascii=False))
        return

    with open("drops.json", "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, separators=(", ", ": "))
    save_snapshot(snapshot, snapshot_path, dry_run)
    commit_and_push(today)


def save_snapshot(snapshot, path, dry_run):
    if dry_run:
        log("DRY_RUN: would save snapshot with %d prices to %s" % (len(snapshot["prices"]), path))
        return
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(snapshot, fh, ensure_ascii=False, separators=(",", ":"))


def commit_and_push(today):
    ident = ["-c", "user.name=emet3b13-ui", "-c", "user.email=e.met3b13@gmail.com"]
    git("add", "drops.json")
    status = git("status", "--porcelain", "--", "drops.json").stdout.strip()
    if not status:
        log("drops.json unchanged on disk — nothing to commit")
        return
    git(*(ident + ["commit", "-m", "تحديث drops.json اليومي %s" % today]))
    branch = git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    for attempt in (1, 2):
        res = git("push", "origin", "HEAD:" + branch, check=False)
        if res.returncode == 0:
            log("pushed to %s on attempt %d" % (branch, attempt))
            return
        log("push attempt %d rejected: %s" % (attempt, (res.stderr or res.stdout).strip()[:400]))
        if attempt == 1:
            rebase = git("pull", "--rebase", "origin", branch, check=False)
            if rebase.returncode != 0:
                git("rebase", "--abort", check=False)
                fail("could not rebase onto origin/%s after a rejected push" % branch)
    fail("push failed twice; drops.json was committed locally but not published")


if __name__ == "__main__":
    main()

import asyncio
import hashlib
import json
import os
import random
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "out" / "raw"
STATE = RAW / "_state.json"
UA = "yozora-data/1.0 (+https://yozora.moe)"
PER_HOST = 3
MAX_TRIES = 4
RETRY = {429, 500, 502, 503, 504}
VAR = re.compile(r"\$\{(\w+)\}")
SECRET_QS = re.compile(r"(client_id=)[^&\s'\"]+")


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def scrub(text):
    return SECRET_QS.sub(r"\1***", str(text))


def expand(url):
    missing = [v for v in VAR.findall(url) if not os.environ.get(v)]
    if missing:
        return None, missing
    return VAR.sub(lambda m: os.environ[m.group(1)], url), []


def retry_after(value, default):
    try:
        return min(float(value), 60)
    except (TypeError, ValueError):
        return default


async def fetch_one(client, src, state, sems):
    sid = src["id"]
    url, missing = expand(src["url"])
    if url is None:
        return sid, {"status": "skipped", "error": "missing env: " + ", ".join(missing)}
    dest = RAW / f"{sid}.{src.get('ext', 'json')}"
    prev = state.get(sid, {})
    headers = {}
    if dest.exists():
        if prev.get("etag"):
            headers["If-None-Match"] = prev["etag"]
        if prev.get("last_modified"):
            headers["If-Modified-Since"] = prev["last_modified"]
    sem = sems[httpx.URL(url).host]
    err = "unknown"
    for attempt in range(1, MAX_TRIES + 1):
        wait = 2 ** attempt + random.random()
        try:
            async with sem, client.stream("GET", url, headers=headers) as r:
                code = r.status_code
                if code == 304:
                    return sid, {**prev, "status": "not_modified", "checked_at": now()}
                if code in RETRY:
                    err = f"HTTP {code}"
                    wait = retry_after(r.headers.get("retry-after"), wait)
                elif code >= 400:
                    err = f"HTTP {code}"
                    break
                else:
                    tmp = dest.with_suffix(dest.suffix + ".part")
                    h, n = hashlib.sha256(), 0
                    with tmp.open("wb") as f:
                        async for chunk in r.aiter_bytes(1 << 20):
                            f.write(chunk)
                            h.update(chunk)
                            n += len(chunk)
                    tmp.replace(dest)
                    return sid, {
                        "status": "ok",
                        "sha256": h.hexdigest(),
                        "bytes": n,
                        "etag": r.headers.get("etag"),
                        "last_modified": r.headers.get("last-modified"),
                        "fetched_at": now(),
                    }
        except (httpx.HTTPError, OSError) as e:
            err = f"{type(e).__name__}: {scrub(e)}"
        if attempt < MAX_TRIES:
            await asyncio.sleep(wait)
    if dest.exists() and prev.get("sha256"):
        return sid, {**prev, "status": "stale", "error": err}
    return sid, {"status": "failed", "error": err}


async def main():
    cfg = yaml.safe_load((ROOT / "sources.yaml").read_text())["sources"]
    RAW.mkdir(parents=True, exist_ok=True)
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    sems = defaultdict(lambda: asyncio.Semaphore(PER_HOST))
    timeout = httpx.Timeout(120, connect=15)
    async with httpx.AsyncClient(headers={"User-Agent": UA}, follow_redirects=True, timeout=timeout) as client:
        results = await asyncio.gather(*(fetch_one(client, s, state, sems) for s in cfg))
    required = {s["id"]: s.get("required", True) for s in cfg}
    bad = []
    for sid, res in results:
        state[sid] = res
        print(f"{sid:24} {res['status']:13} {res.get('bytes', '-')!s:>12}  {res.get('error', '')}")
        if res["status"] in ("failed", "skipped") and required[sid]:
            bad.append(sid)
    STATE.write_text(json.dumps(state, indent=1))
    if bad:
        print("REQUIRED SOURCES FAILED:", ", ".join(bad), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())

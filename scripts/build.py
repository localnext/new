import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import yaml
import zstandard as zstd

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "out" / "raw"
LIMIT = 1900 * 1024 * 1024
USABLE = ("ok", "not_modified", "stale")

FRIBB = {"anilist": "anilist_id", "mal": "mal_id", "anidb": "anidb_id", "kitsu": "kitsu_id",
         "tmdb": "themoviedb_id", "tvdb": "thetvdb_id", "imdb": "imdb_id", "livechart": "livechart_id",
         "anisearch": "anisearch_id", "anime_planet": "anime-planet_id", "ann": "animenewsnetwork_id",
         "simkl": "simkl_id"}
ANIMEAPI = {"anilist": "anilist", "mal": "myanimelist", "anidb": "anidb", "kitsu": "kitsu", "tmdb": "themoviedb",
            "tvdb": "thetvdb", "imdb": "imdb", "livechart": "livechart", "anisearch": "anisearch",
            "anime_planet": "animeplanet", "ann": "animenewsnetwork", "simkl": "simkl", "shikimori": "shikimori",
            "syobocal": "shoboi", "annict": "annict", "hikka": "hikka", "kaize": "kaize", "notify": "notify"}
IDCOLS = sorted(set(FRIBB) | set(ANIMEAPI))


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load(sid):
    return json.loads((RAW / f"{sid}.json").read_text("utf-8"))


def items_of(data):
    if isinstance(data, dict):
        inner = data.get("data", data)
        data = list(inner.values()) if isinstance(inner, dict) else inner
    return [a for a in data if isinstance(a, dict)]


def scalar(v):
    if isinstance(v, list):
        return scalar(v[0]) if v else None
    if isinstance(v, dict):
        for k, vals in v.items():
            if vals:
                return f"{k}:{scalar(vals)}"
        return None
    return None if v in (None, "") else str(v)


def build_ids(selected):
    rows, by_al, by_mal = [], {}, {}

    def upsert(rec):
        row = by_al.get(rec["anilist"]) if rec.get("anilist") else None
        if row is None and rec.get("mal"):
            row = by_mal.get(rec["mal"])
        if row is None:
            row = {}
            rows.append(row)
        for k, v in rec.items():
            if v is not None and k not in row:
                row[k] = v
        if row.get("anilist"):
            by_al[row["anilist"]] = row
        if row.get("mal"):
            by_mal[row["mal"]] = row

    if "animeapi" in selected:
        for a in items_of(load("animeapi")):
            rec = {k: scalar(a.get(v)) for k, v in ANIMEAPI.items()}
            rec["title"] = a.get("title")
            upsert(rec)
    if "fribb_anime_lists" in selected:
        for a in items_of(load("fribb_anime_lists")):
            rec = {k: scalar(a.get(v)) for k, v in FRIBB.items()}
            rec["type"] = a.get("type")
            upsert(rec)

    out, seen = [], set()
    for r in rows:
        yid = f"al{r['anilist']}" if r.get("anilist") else f"mal{r['mal']}" if r.get("mal") else None
        if yid and yid not in seen:
            seen.add(yid)
            r["yid"] = yid
            out.append(r)
    return out


def write_db(path, ids, selected):
    cols = ["title", "type"] + IDCOLS
    with closing(sqlite3.connect(path)) as con:
        con.execute("CREATE TABLE ids (yid TEXT PRIMARY KEY, " + ", ".join(f"{c} TEXT" for c in cols) + ", h TEXT)")
        batch = []
        for r in ids:
            vals = [r.get(c) for c in cols]
            h = hashlib.sha1(json.dumps(vals).encode()).hexdigest()
            batch.append([r["yid"], *vals, h])
        con.executemany(f"INSERT INTO ids VALUES ({','.join('?' * (len(cols) + 2))})", batch)
        for c in ("anilist", "mal", "kitsu", "tvdb", "tmdb"):
            con.execute(f"CREATE INDEX idx_{c} ON ids({c})")
        if "bangumi_data" in selected:
            con.execute("CREATE TABLE bangumi_items (title TEXT, begin TEXT, json TEXT)")
            items = load("bangumi_data").get("items", [])
            con.executemany("INSERT INTO bangumi_items VALUES (?,?,?)",
                            [(i.get("title"), i.get("begin"), json.dumps(i, ensure_ascii=False)) for i in items])
        con.commit()
        con.execute("VACUUM")


def zst(src, dst):
    with open(src, "rb") as i, open(dst, "wb") as o:
        zstd.ZstdCompressor(level=19, threads=-1).copy_stream(i, o)


def split_if_big(path):
    if path.stat().st_size <= LIMIT:
        return [path]
    parts, n = [], 1
    with path.open("rb") as f:
        while True:
            p = path.with_name(f"{path.name}.part{n:03d}")
            written = 0
            with p.open("wb") as o:
                while written < LIMIT:
                    chunk = f.read(min(1 << 24, LIMIT - written))
                    if not chunk:
                        break
                    o.write(chunk)
                    written += len(chunk)
            if written == 0:
                p.unlink()
                break
            parts.append(p)
            n += 1
    path.unlink()
    return parts


def read_prev(prev_zst):
    if not prev_zst or not Path(prev_zst).exists():
        return None
    tmp = ROOT / "out" / "prev.sqlite"
    with open(prev_zst, "rb") as i, open(tmp, "wb") as o:
        zstd.ZstdDecompressor().copy_stream(i, o)
    with closing(sqlite3.connect(tmp)) as con:
        return dict(con.execute("SELECT yid, h FROM ids"))


def digest_for(cfg, state, public):
    pairs = sorted((s["id"], state.get(s["id"], {}).get("sha256") or "") for s in cfg if s["redistribute"] or not public)
    return hashlib.sha256(json.dumps(pairs).encode()).hexdigest()


def prev_digest(path):
    if path and Path(path).exists():
        return json.loads(Path(path).read_text()).get("inputs_digest")
    return None


def make_bundle(out_dir, cfg, state, public, prev_hashes, digest):
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    selected = {s["id"] for s in cfg
                if (s["redistribute"] or not public) and state.get(s["id"], {}).get("status") in USABLE}
    ids = build_ids(selected)
    if not ids:
        raise SystemExit("no id rows produced - refusing to publish an empty database")
    work = ROOT / "out" / ("pub.sqlite" if public else "priv.sqlite")
    work.unlink(missing_ok=True)
    write_db(work, ids, selected)
    with closing(sqlite3.connect(work)) as con:
        cur = dict(con.execute("SELECT yid, h FROM ids"))
    assets = []
    z = out_dir / "yozora.sqlite.zst"
    zst(work, z)
    assets += split_if_big(z)
    for s in cfg:
        if s["id"] in selected:
            ext = s.get("ext", "json")
            dst = out_dir / f"raw-{s['id']}.{ext}.zst"
            zst(RAW / f"{s['id']}.{ext}", dst)
            assets += split_if_big(dst)
    if prev_hashes is not None:
        added = sorted(set(cur) - set(prev_hashes))
        removed = sorted(set(prev_hashes) - set(cur))
        changed = sorted(k for k in cur if k in prev_hashes and cur[k] != prev_hashes[k])
        diff = {"added": added[:50000], "removed": removed[:50000], "changed": changed[:50000],
                "counts": {"added": len(added), "removed": len(removed), "changed": len(changed)}}
        p = out_dir / "changes.json"
        p.write_text(json.dumps(diff))
        assets.append(p)
    manifest = {
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "public": public,
        "inputs_digest": digest,
        "rows": len(cur),
        "sources": [{"id": s["id"], "license": s.get("license"), "status": state.get(s["id"], {}).get("status"),
                     "sha256": state.get(s["id"], {}).get("sha256")} for s in cfg if s["id"] in selected],
        "assets": [{"name": a.name, "bytes": a.stat().st_size, "sha256": sha256(a)} for a in assets],
        "note": "assets named *.partNNN must be concatenated in order before zstd -d",
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=1))
    notes = ["# Yozora data bundle", f"Built {manifest['built_at']} - {len(cur)} ID rows.", "", "## Sources & attribution"]
    for s in cfg:
        if s["id"] in selected:
            tail = f" - {s['attribution']}" if s.get("attribution") else ""
            notes.append(f"- **{s['id']}** - {s.get('license')}{tail}")
    (out_dir / "NOTES.md").write_text("\n".join(notes) + "\n")


def emit(**kv):
    if out := os.environ.get("GITHUB_OUTPUT"):
        with open(out, "a") as f:
            for k, v in kv.items():
                f.write(f"{k}={'true' if v else 'false'}\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prev-manifest")
    ap.add_argument("--prev-private-manifest")
    ap.add_argument("--prev-db")
    ap.add_argument("--private", action="store_true")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args()
    cfg = yaml.safe_load((ROOT / "sources.yaml").read_text())["sources"]
    for s in cfg:
        s.setdefault("redistribute", False)
    state = json.loads((RAW / "_state.json").read_text())
    d_pub = digest_for(cfg, state, True)
    d_priv = digest_for(cfg, state, False)
    pub_changed = a.force or d_pub != prev_digest(a.prev_manifest)
    priv_changed = a.private and (a.force or d_priv != prev_digest(a.prev_private_manifest))
    emit(changed=pub_changed, private_changed=priv_changed)
    if not pub_changed and not priv_changed:
        print("No upstream changes - skipping build.")
        return
    if pub_changed:
        make_bundle(ROOT / "dist", cfg, state, True, read_prev(a.prev_db), d_pub)
        print("Built dist/")
    if priv_changed:
        make_bundle(ROOT / "dist-private", cfg, state, False, None, d_priv)
        print("Built dist-private/")


if __name__ == "__main__":
    main()

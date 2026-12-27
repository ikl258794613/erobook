#!/usr/bin/env python3
"""erobook：純文字紀錄＋標籤管理。只在本機運作，只用 Python 標準函式庫。"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import traceback
import unicodedata
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
LOCK = threading.Lock()
MAX_BODY = 200 * 1024 * 1024
AUTO_BACKUP_KEEP = 10
# 頁面本身以外，可以直接取用的檔案（都不含資料）
STATIC = {
    "/manifest.webmanifest": "application/manifest+json",
    "/icon.png": "image/png",
}

DEFAULT_CATEGORIES = [
    ("作家", "#3b82f6", 1),
    ("題材", "#10b981", 0),
    ("人設", "#f59e0b", 0),
    ("分鏡", "#8b5cf6", 0),
    ("動作", "#ef4444", 0),
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS categories(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  name_norm TEXT NOT NULL UNIQUE,
  color TEXT NOT NULL,
  sort INTEGER NOT NULL DEFAULT 0,
  is_author INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS tags(
  id INTEGER PRIMARY KEY,
  category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  name_norm TEXT NOT NULL,
  UNIQUE(category_id, name_norm));
CREATE TABLE IF NOT EXISTS books(
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,
  title_norm TEXT NOT NULL,
  rating INTEGER,
  note TEXT NOT NULL DEFAULT '',
  note_norm TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_books_title ON books(title_norm);
CREATE TABLE IF NOT EXISTS book_urls(
  id INTEGER PRIMARY KEY,
  book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
  url TEXT NOT NULL,
  url_norm TEXT NOT NULL,
  sort INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_urls_book ON book_urls(book_id);
CREATE INDEX IF NOT EXISTS idx_urls_norm ON book_urls(url_norm);
CREATE TABLE IF NOT EXISTS book_tags(
  book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
  tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
  PRIMARY KEY(book_id, tag_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_bt_tag ON book_tags(tag_id, book_id);
CREATE TABLE IF NOT EXISTS tag_map(
  site_norm TEXT PRIMARY KEY,
  site_name TEXT NOT NULL,
  tag_id INTEGER REFERENCES tags(id) ON DELETE CASCADE,
  ignored INTEGER NOT NULL DEFAULT 0) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_map_tag ON tag_map(tag_id);
"""

SORTS = {
    "created_desc": "b.created_at DESC, b.id DESC",
    "updated_desc": "b.updated_at DESC, b.id DESC",
    "title_asc": "b.title_norm, b.id",
    "rating_desc": "b.rating IS NULL, b.rating DESC, b.id DESC",
}

_WS = re.compile(r"\s+")
_COLOR = re.compile(r"#[0-9a-fA-F]{6}")
_TOKEN = re.compile(r'-?(?:[^\s":]+:)?"[^"]*"|\S+')


class ApiError(Exception):
    def __init__(self, status, message, **extra):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


# ---------- 文字正規化 ----------

def norm(s):
    """比對用：全形半形、大小寫、平假名片假名視為相同。"""
    s = unicodedata.normalize("NFKC", s or "").casefold()
    s = "".join(chr(ord(c) - 0x60) if "\u30a1" <= c <= "\u30f6" else c for c in s)
    return _WS.sub(" ", s).strip()


def clean(s):
    return _WS.sub(" ", s or "").strip() if isinstance(s, str) else ""


def url_norm(u):
    s = norm(u)
    s = re.sub(r"^https?://", "", s)
    s = re.sub(r"^www\.", "", s)
    return s.rstrip("/")


def now():
    return datetime.now().isoformat(timespec="seconds")


# ---------- 資料庫 ----------

def db_connect(path):
    con = sqlite3.connect(path, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    con.execute("PRAGMA foreign_keys=ON")
    if not con.execute("SELECT 1 FROM categories LIMIT 1").fetchone():
        for i, (name, color, is_author) in enumerate(DEFAULT_CATEGORIES):
            con.execute(
                "INSERT INTO categories(name,name_norm,color,sort,is_author) VALUES(?,?,?,?,?)",
                (name, norm(name), color, i, is_author))
    con.commit()
    return con


def get_meta(db, backup_dir):
    cats = [dict(r) for r in db.execute(
        "SELECT id,name,color,sort,is_author FROM categories ORDER BY sort,id")]
    by_id = {c["id"]: c for c in cats}
    for c in cats:
        c["tags"] = []
    for r in db.execute(
            "SELECT t.id,t.name,t.category_id,COUNT(bt.book_id) n FROM tags t "
            "LEFT JOIN book_tags bt ON bt.tag_id=t.id GROUP BY t.id ORDER BY n DESC,t.name_norm"):
        by_id[r["category_id"]]["tags"].append({"id": r["id"], "name": r["name"], "count": r["n"]})
    total = db.execute("SELECT COUNT(*) FROM books").fetchone()[0]
    return {"categories": cats, "book_count": total, "backup_dir": str(backup_dir)}


def load_books(db, ids):
    if not ids:
        return []
    ph = ",".join("?" * len(ids))
    books = {r["id"]: {**dict(r), "urls": [], "tags": []} for r in db.execute(
        f"SELECT id,title,rating,note,created_at,updated_at FROM books WHERE id IN ({ph})", ids)}
    for r in db.execute(
            f"SELECT book_id,url FROM book_urls WHERE book_id IN ({ph}) ORDER BY sort,id", ids):
        books[r["book_id"]]["urls"].append(r["url"])
    for r in db.execute(
            f"SELECT bt.book_id,t.id,t.name,t.category_id FROM book_tags bt "
            f"JOIN tags t ON t.id=bt.tag_id JOIN categories c ON c.id=t.category_id "
            f"WHERE bt.book_id IN ({ph}) ORDER BY c.sort,c.id,t.name_norm", ids):
        books[r["book_id"]]["tags"].append(
            {"id": r["id"], "name": r["name"], "category_id": r["category_id"]})
    return [books[i] for i in ids if i in books]


def int_list(s):
    return [int(x) for x in (s or "").split(",") if x.strip().isdigit()]


TEXT_MATCH = (
    "(instr(b.title_norm,?)>0 OR instr(b.note_norm,?)>0 "
    "OR EXISTS(SELECT 1 FROM book_tags bt JOIN tags t ON t.id=bt.tag_id "
    "WHERE bt.book_id=b.id AND instr(t.name_norm,?)>0) "
    "OR EXISTS(SELECT 1 FROM book_urls u WHERE u.book_id=b.id AND instr(lower(u.url),?)>0))")
CAT_MATCH = (
    "EXISTS(SELECT 1 FROM book_tags bt JOIN tags t ON t.id=bt.tag_id "
    "WHERE bt.book_id=b.id AND t.category_id=? AND instr(t.name_norm,?)>0)")
TAG_MATCH = "EXISTS(SELECT 1 FROM book_tags bt WHERE bt.book_id=b.id AND bt.tag_id=?)"


def list_books(db, q):
    get = lambda k, d="": (q.get(k) or [d])[0]
    where, args = [], []
    for tid in int_list(get("inc")):
        where.append(TAG_MATCH)
        args.append(tid)
    for tid in int_list(get("exc")):
        where.append("NOT " + TAG_MATCH)
        args.append(tid)

    cats = {r["name_norm"]: r["id"] for r in db.execute("SELECT id,name_norm FROM categories")}
    for tok in _TOKEN.findall(unicodedata.normalize("NFKC", get("q"))):
        neg = tok.startswith("-") and len(tok) > 1
        if neg:
            tok = tok[1:]
        cat_id = None
        if ":" in tok:
            prefix, rest = tok.split(":", 1)
            if norm(prefix) in cats and rest.strip('"').strip():
                cat_id, tok = cats[norm(prefix)], rest
        val = norm(tok.strip('"'))
        if not val:
            continue
        if cat_id is not None:
            clause, cargs = CAT_MATCH, [cat_id, val]
        else:
            clause, cargs = TEXT_MATCH, [val] * 4
        where.append(("NOT " if neg else "") + clause)
        args += cargs

    min_rating = get("min_rating")
    if min_rating.isdigit() and int(min_rating) > 0:
        where.append("b.rating >= ?")
        args.append(int(min_rating))

    wsql = (" WHERE " + " AND ".join(where)) if where else ""
    total = db.execute(f"SELECT COUNT(*) FROM books b{wsql}", args).fetchone()[0]
    size = min(max(int(get("size", "50") or 50), 1), 500)
    page = max(int(get("page", "1") or 1), 1)
    order = SORTS.get(get("sort"), SORTS["created_desc"])
    ids = [r[0] for r in db.execute(
        f"SELECT b.id FROM books b{wsql} ORDER BY {order} LIMIT ? OFFSET ?",
        args + [size, (page - 1) * size])]
    return {"total": total, "page": page, "size": size, "books": load_books(db, ids)}


def get_or_create_tag(db, cat_id, name):
    n = norm(name)
    row = db.execute("SELECT id FROM tags WHERE category_id=? AND name_norm=?", (cat_id, n)).fetchone()
    if row:
        return row[0]
    return db.execute("INSERT INTO tags(category_id,name,name_norm) VALUES(?,?,?)",
                      (cat_id, name, n)).lastrowid


def save_book(db, book_id, data):
    if not isinstance(data, dict):
        raise ApiError(400, "資料格式錯誤")
    title = clean(data.get("title"))
    if not title:
        raise ApiError(400, "標題不可空白")
    rating = data.get("rating")
    if rating in (None, "", 0):
        rating = None
    else:
        try:
            rating = int(rating)
        except (TypeError, ValueError):
            raise ApiError(400, "評分必須是 1 到 5")
        if not 1 <= rating <= 5:
            raise ApiError(400, "評分必須是 1 到 5")
    note = (data.get("note") or "").strip() if isinstance(data.get("note"), (str, type(None))) else ""
    ts = now()
    if book_id is None:
        book_id = db.execute(
            "INSERT INTO books(title,title_norm,rating,note,note_norm,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?)", (title, norm(title), rating, note, norm(note), ts, ts)).lastrowid
    else:
        cur = db.execute(
            "UPDATE books SET title=?,title_norm=?,rating=?,note=?,note_norm=?,updated_at=? WHERE id=?",
            (title, norm(title), rating, note, norm(note), ts, book_id))
        if cur.rowcount == 0:
            raise ApiError(404, "找不到這筆紀錄")

    db.execute("DELETE FROM book_urls WHERE book_id=?", (book_id,))
    seen = set()
    for i, u in enumerate(data.get("urls") or []):
        u = u.strip() if isinstance(u, str) else ""
        if u and url_norm(u) not in seen:
            seen.add(url_norm(u))
            db.execute("INSERT INTO book_urls(book_id,url,url_norm,sort) VALUES(?,?,?,?)",
                       (book_id, u, url_norm(u), i))

    db.execute("DELETE FROM book_tags WHERE book_id=?", (book_id,))
    for cat_id, names in (data.get("tags") or {}).items():
        try:
            cat_id = int(cat_id)
        except (TypeError, ValueError):
            raise ApiError(400, "分類不存在")
        if not db.execute("SELECT 1 FROM categories WHERE id=?", (cat_id,)).fetchone():
            raise ApiError(400, "分類不存在")
        for name in names or []:
            name = clean(name)
            if name:
                db.execute("INSERT OR IGNORE INTO book_tags(book_id,tag_id) VALUES(?,?)",
                           (book_id, get_or_create_tag(db, cat_id, name)))
    return load_books(db, [book_id])[0]


def find_dups(db, data):
    try:
        exclude = int(data.get("exclude_id") or 0)
    except (TypeError, ValueError):
        exclude = 0
    out = {}

    def add(row, reason):
        item = out.setdefault(row["id"], {"id": row["id"], "title": row["title"], "reasons": []})
        if reason not in item["reasons"]:
            item["reasons"].append(reason)

    t = norm(data.get("title") if isinstance(data.get("title"), str) else "")
    if t:
        for r in db.execute("SELECT id,title FROM books WHERE title_norm=? AND id!=?", (t, exclude)):
            add(r, "標題相同")
    for u in data.get("urls") or []:
        n = url_norm(u) if isinstance(u, str) else ""
        if n:
            for r in db.execute(
                    "SELECT b.id,b.title FROM book_urls u JOIN books b ON b.id=u.book_id "
                    "WHERE u.url_norm=? AND b.id!=?", (n, exclude)):
                add(r, "網址相同")
    return {"dups": list(out.values())}


# ---------- 分類與標籤 ----------

def check_color(c):
    if not isinstance(c, str) or not _COLOR.fullmatch(c):
        raise ApiError(400, "顏色格式錯誤")
    return c.lower()


def create_category(db, data):
    name = clean(data.get("name"))
    if not name:
        raise ApiError(400, "分類名稱不可空白")
    if ":" in unicodedata.normalize("NFKC", name):
        raise ApiError(400, "分類名稱不能包含冒號")
    if db.execute("SELECT 1 FROM categories WHERE name_norm=?", (norm(name),)).fetchone():
        raise ApiError(409, f"分類「{name}」已存在")
    color = check_color(data.get("color") or "#64748b")
    sort = db.execute("SELECT COALESCE(MAX(sort),-1)+1 FROM categories").fetchone()[0]
    cid = db.execute("INSERT INTO categories(name,name_norm,color,sort) VALUES(?,?,?,?)",
                     (name, norm(name), color, sort)).lastrowid
    return {"id": cid}


def update_category(db, cid, data):
    row = db.execute("SELECT * FROM categories WHERE id=?", (cid,)).fetchone()
    if not row:
        raise ApiError(404, "找不到分類")
    name = clean(data["name"]) if "name" in data else row["name"]
    if not name:
        raise ApiError(400, "分類名稱不可空白")
    if ":" in unicodedata.normalize("NFKC", name):
        raise ApiError(400, "分類名稱不能包含冒號")
    if db.execute("SELECT 1 FROM categories WHERE name_norm=? AND id!=?", (norm(name), cid)).fetchone():
        raise ApiError(409, f"分類「{name}」已存在")
    color = check_color(data["color"]) if "color" in data else row["color"]
    db.execute("UPDATE categories SET name=?,name_norm=?,color=? WHERE id=?",
               (name, norm(name), color, cid))
    return {"ok": True}


def reorder_categories(db, data):
    ids = data.get("ids")
    if not isinstance(ids, list):
        raise ApiError(400, "資料格式錯誤")
    for i, cid in enumerate(ids):
        db.execute("UPDATE categories SET sort=? WHERE id=?", (i, int(cid)))
    return {"ok": True}


def delete_category(db, cid):
    row = db.execute("SELECT * FROM categories WHERE id=?", (cid,)).fetchone()
    if not row:
        raise ApiError(404, "找不到分類")
    if row["is_author"]:
        raise ApiError(400, "作家分類不能刪除（可以改名）")
    db.execute("DELETE FROM categories WHERE id=?", (cid,))
    return {"ok": True}


def update_tag(db, tid, data):
    row = db.execute("SELECT * FROM tags WHERE id=?", (tid,)).fetchone()
    if not row:
        raise ApiError(404, "找不到標籤")
    name = clean(data["name"]) if "name" in data else row["name"]
    if not name:
        raise ApiError(400, "標籤名稱不可空白")
    try:
        cat_id = int(data.get("category_id", row["category_id"]))
    except (TypeError, ValueError):
        raise ApiError(400, "分類不存在")
    if not db.execute("SELECT 1 FROM categories WHERE id=?", (cat_id,)).fetchone():
        raise ApiError(400, "分類不存在")
    other = db.execute("SELECT id,name FROM tags WHERE category_id=? AND name_norm=? AND id!=?",
                       (cat_id, norm(name), tid)).fetchone()
    if other:
        if not data.get("merge"):
            raise ApiError(409, f"「{other['name']}」已存在", conflict=other["name"])
        db.execute("INSERT OR IGNORE INTO book_tags(book_id,tag_id) "
                   "SELECT book_id,? FROM book_tags WHERE tag_id=?", (other["id"], tid))
        db.execute("UPDATE tag_map SET tag_id=? WHERE tag_id=?", (other["id"], tid))
        db.execute("DELETE FROM tags WHERE id=?", (tid,))
        return {"ok": True, "merged_into": other["id"]}
    db.execute("UPDATE tags SET name=?,name_norm=?,category_id=? WHERE id=?",
               (name, norm(name), cat_id, tid))
    return {"ok": True}


def delete_tag(db, tid):
    if db.execute("DELETE FROM tags WHERE id=?", (tid,)).rowcount == 0:
        raise ApiError(404, "找不到標籤")
    return {"ok": True}


def prune_tags(db):
    # 網站對應表指到的標籤即使還沒有紀錄使用也保留，否則對應會跟著消失
    cur = db.execute(
        "DELETE FROM tags WHERE id NOT IN (SELECT DISTINCT tag_id FROM book_tags) "
        "AND id NOT IN (SELECT tag_id FROM tag_map WHERE tag_id IS NOT NULL)")
    return {"deleted": cur.rowcount}


# ---------- 網站標籤對應 ----------

def map_row(db, key):
    return db.execute(
        "SELECT m.site_name,m.ignored,t.id,t.name,t.category_id FROM tag_map m "
        "LEFT JOIN tags t ON t.id=m.tag_id WHERE m.site_norm=?", (key,)).fetchone()


def tag_dict(row):
    return {"id": row["id"], "name": row["name"], "category_id": row["category_id"]}


def resolve_names(db, data):
    """網站上的名稱 → 已對應／已忽略／沒見過。名稱跟既有標籤完全相同且只有一個時自動視為對應。"""
    names = data.get("names")
    if not isinstance(names, list):
        raise ApiError(400, "資料格式錯誤")
    out = []
    for name in names[:500]:
        key = norm(name) if isinstance(name, str) else ""
        item = {"name": name, "status": "new", "tag": None}
        row = map_row(db, key) if key else None
        if row and row["ignored"]:
            item["status"] = "ignored"
        elif row and row["id"] is not None:
            item.update(status="mapped", tag=tag_dict(row))
        elif key:
            same = db.execute("SELECT id,name,category_id FROM tags WHERE name_norm=?", (key,)).fetchall()
            if len(same) == 1:
                item.update(status="mapped", tag=tag_dict(same[0]), auto=True)
        out.append(item)
    return {"items": out}


def drop_if_orphan(db, tag_id):
    """改掉或取消對應後，原本指到的標籤如果沒有任何紀錄、也沒有其他對應在用，就一起刪掉。"""
    if tag_id is None:
        return
    db.execute(
        "DELETE FROM tags WHERE id=? AND NOT EXISTS(SELECT 1 FROM book_tags WHERE tag_id=?) "
        "AND NOT EXISTS(SELECT 1 FROM tag_map WHERE tag_id=?)", (tag_id, tag_id, tag_id))


def mapped_tag_id(db, key):
    row = db.execute("SELECT tag_id FROM tag_map WHERE site_norm=?", (key,)).fetchone()
    return row["tag_id"] if row else None


def set_map(db, data):
    site = clean(data.get("site"))
    key = norm(site)
    if not key:
        raise ApiError(400, "名稱不可空白")
    previous = mapped_tag_id(db, key)
    if data.get("ignored"):
        db.execute("INSERT OR REPLACE INTO tag_map(site_norm,site_name,tag_id,ignored) VALUES(?,?,NULL,1)",
                   (key, site))
        drop_if_orphan(db, previous)
        return {"status": "ignored", "tag": None}
    try:
        cat_id = int(data.get("category_id"))
    except (TypeError, ValueError):
        raise ApiError(400, "分類不存在")
    if not db.execute("SELECT 1 FROM categories WHERE id=?", (cat_id,)).fetchone():
        raise ApiError(400, "分類不存在")
    name = clean(data.get("name")) or site
    tag_id = get_or_create_tag(db, cat_id, name)
    db.execute("INSERT OR REPLACE INTO tag_map(site_norm,site_name,tag_id,ignored) VALUES(?,?,?,0)",
               (key, site, tag_id))
    if previous != tag_id:
        drop_if_orphan(db, previous)
    row = db.execute("SELECT id,name,category_id FROM tags WHERE id=?", (tag_id,)).fetchone()
    return {"status": "mapped", "tag": tag_dict(row)}


def delete_map(db, data):
    key = norm(clean(data.get("site")))
    previous = mapped_tag_id(db, key)
    db.execute("DELETE FROM tag_map WHERE site_norm=?", (key,))
    drop_if_orphan(db, previous)
    return {"ok": True}


def list_map(db):
    rows = db.execute(
        "SELECT m.site_name,m.ignored,t.id,t.name,t.category_id FROM tag_map m "
        "LEFT JOIN tags t ON t.id=m.tag_id ORDER BY m.site_norm")
    return {"items": [{"site": r["site_name"], "ignored": bool(r["ignored"]),
                       "tag": tag_dict(r) if r["id"] is not None else None} for r in rows]}


def bookmarklet(port):
    code = (ROOT / "bookmarklet.js").read_text(encoding="utf-8")
    return {"code": code.replace("__BASE__", f"http://127.0.0.1:{port}/")}


# ---------- 備份與還原 ----------

def export_data(db):
    cats = []
    names = {}
    for c in db.execute("SELECT id,name,color,is_author FROM categories ORDER BY sort,id"):
        names[c["id"]] = c["name"]
        tags = [r[0] for r in db.execute(
            "SELECT name FROM tags WHERE category_id=? ORDER BY name_norm", (c["id"],))]
        cats.append({"name": c["name"], "color": c["color"],
                     "is_author": bool(c["is_author"]), "tags": tags})
    ids = [r[0] for r in db.execute("SELECT id FROM books ORDER BY created_at,id")]
    books = []
    for b in load_books(db, ids):
        tags = {}
        for t in b["tags"]:
            tags.setdefault(names[t["category_id"]], []).append(t["name"])
        books.append({"title": b["title"], "rating": b["rating"], "note": b["note"],
                      "urls": b["urls"], "tags": tags,
                      "created_at": b["created_at"], "updated_at": b["updated_at"]})
    tag_map = []
    for m in list_map(db)["items"]:
        if m["ignored"]:
            tag_map.append({"site": m["site"], "ignored": True})
        elif m["tag"]:
            tag_map.append({"site": m["site"], "category": names[m["tag"]["category_id"]],
                            "tag": m["tag"]["name"]})
    return {"categories": cats, "books": books, "tag_map": tag_map}


def data_hash(data):
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def write_backup(db, backup_dir, kind=""):
    """kind：'' 手動、'auto' 啟動時自動、'before-import' 匯入前。"""
    data = export_data(db)
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = f"erobook-{kind + '-' if kind else ''}{stamp}.json"
    payload = {"app": "erobook", "format": 1, "exported_at": now(),
               "book_count": len(data["books"]), "hash": data_hash(data), **data}
    tmp = backup_dir / (name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, backup_dir / name)
    if kind == "auto":
        autos = sorted(backup_dir.glob("erobook-auto-*.json"))
        for old in autos[:-AUTO_BACKUP_KEEP]:
            old.unlink()
    return {"name": name, "path": str(backup_dir / name), "book_count": len(data["books"])}


def auto_backup(db, backup_dir):
    """啟動時備份一次；內容跟最新一份備份相同就跳過。"""
    data = export_data(db)
    if not data["books"]:
        return None
    files = sorted(backup_dir.glob("erobook-*.json"), key=lambda p: p.stat().st_mtime)
    if files:
        try:
            if json.loads(files[-1].read_text(encoding="utf-8")).get("hash") == data_hash(data):
                return None
        except (OSError, ValueError):
            pass
    return write_backup(db, backup_dir, "auto")


def list_backups(backup_dir):
    files = sorted(backup_dir.glob("erobook-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    return {"dir": str(backup_dir), "files": [
        {"name": p.name, "size": p.stat().st_size,
         "mtime": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")}
        for p in files[:30]]}


def import_data(db, backup_dir, payload):
    if (not isinstance(payload, dict) or not isinstance(payload.get("categories"), list)
            or not isinstance(payload.get("books"), list)):
        raise ApiError(400, "這不是 erobook 的備份檔")
    saved = None
    if db.execute("SELECT 1 FROM books LIMIT 1").fetchone():
        saved = write_backup(db, backup_dir, "before-import")["name"]

    db.execute("DELETE FROM books")
    db.execute("DELETE FROM tag_map")
    db.execute("DELETE FROM categories")
    cat_ids = {}
    has_author = any(isinstance(c, dict) and c.get("is_author") for c in payload["categories"])
    for i, c in enumerate(payload["categories"]):
        name = clean(c.get("name")) if isinstance(c, dict) else ""
        if not name or norm(name) in cat_ids:
            continue
        color = c.get("color") if isinstance(c.get("color"), str) and _COLOR.fullmatch(c["color"]) else "#64748b"
        is_author = 1 if (c.get("is_author") and 1 not in [v[1] for v in cat_ids.values()]) else 0
        if not has_author and norm(name) == norm("作家"):
            is_author, has_author = 1, True
        cid = db.execute("INSERT INTO categories(name,name_norm,color,sort,is_author) VALUES(?,?,?,?,?)",
                         (name, norm(name), color, i, is_author)).lastrowid
        cat_ids[norm(name)] = (cid, is_author)
        for t in c.get("tags") or []:
            if clean(t):
                get_or_create_tag(db, cid, clean(t))
    if not any(v[1] for v in cat_ids.values()):
        cid = db.execute("INSERT INTO categories(name,name_norm,color,sort,is_author) VALUES(?,?,?,?,1)",
                         ("作家", norm("作家"), "#3b82f6", -1)).lastrowid
        cat_ids[norm("作家")] = (cid, 1)

    count = 0
    for b in payload["books"]:
        if not isinstance(b, dict) or not clean(b.get("title")):
            continue
        tags = {}
        for cname, names in (b.get("tags") or {}).items():
            key = norm(cname)
            if key not in cat_ids:
                cid = db.execute("INSERT INTO categories(name,name_norm,color,sort) VALUES(?,?,?,?)",
                                 (clean(cname), key, "#64748b", len(cat_ids))).lastrowid
                cat_ids[key] = (cid, 0)
            tags[cat_ids[key][0]] = names
        saved_book = save_book(db, None, {"title": b["title"], "rating": b.get("rating"),
                                          "note": b.get("note"), "urls": b.get("urls"), "tags": tags})
        created = b.get("created_at") or saved_book["created_at"]
        updated = b.get("updated_at") or created
        db.execute("UPDATE books SET created_at=?,updated_at=? WHERE id=?",
                   (str(created), str(updated), saved_book["id"]))
        count += 1

    for m in payload.get("tag_map") or []:
        if not isinstance(m, dict) or not clean(m.get("site")):
            continue
        if m.get("ignored"):
            set_map(db, {"site": m["site"], "ignored": True})
        elif norm(m.get("category") if isinstance(m.get("category"), str) else "") in cat_ids and clean(m.get("tag")):
            set_map(db, {"site": m["site"], "category_id": cat_ids[norm(m["category"])][0], "name": m["tag"]})
    return {"imported": count, "previous_backup": saved}


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "erobook"

    def log_message(self, *args):
        pass

    def send_body(self, status, body, ctype):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self' data:; manifest-src 'self'; "
            "base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, obj):
        self.send_body(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

    def local_hosts(self):
        port = self.server.server_address[1]
        return {f"127.0.0.1:{port}", f"localhost:{port}"}

    def allowed(self, method):
        """只接受從本頁面發出的請求，擋掉其他網站對本機的呼叫。"""
        hosts = self.local_hosts()
        if self.headers.get("Host", "") not in hosts:
            return False
        origin = self.headers.get("Origin")
        if origin and origin not in {"http://" + h for h in hosts}:
            return False
        if self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
            return False
        if method != "GET" and not self.headers.get("Content-Type", "").startswith("application/json"):
            return False
        return True

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ApiError(413, "檔案太大")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            raise ApiError(400, "資料格式錯誤")

    def handle_any(self, method):
        if method != "GET":
            self.close_connection = True  # 出錯時可能沒讀完請求內容，不重用連線
        u = urlparse(self.path)
        # 頁面本身不含資料，允許從其他網站開啟（書籤擷取工具會從作品頁開新分頁過來）
        if (method == "GET" and u.path in ("/", "/index.html")
                and self.headers.get("Host", "") in self.local_hosts()):
            self.send_body(200, (ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
            return
        if (method == "GET" and u.path in STATIC and (ROOT / u.path[1:]).is_file()
                and self.headers.get("Host", "") in self.local_hosts()):
            self.send_body(200, (ROOT / u.path[1:]).read_bytes(), STATIC[u.path])
            return
        if not self.allowed(method):
            self.send_json(403, {"error": "拒絕存取"})
            return
        if not u.path.startswith("/api/"):
            self.send_json(404, {"error": "找不到"})
            return
        db = self.server.db
        try:
            body = self.read_json() if method in ("POST", "PUT") else None
            with LOCK:
                try:
                    result = self.route(db, method, u.path, parse_qs(u.query), body)
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
            self.send_json(200, result)
        except ApiError as e:
            self.send_json(e.status, {"error": e.message, **e.extra})
        except Exception as e:
            traceback.print_exc()
            self.send_json(500, {"error": f"伺服器錯誤：{e}"})

    def route(self, db, method, path, query, body):
        bdir = self.server.backup_dir
        if method in ("POST", "PUT") and not isinstance(body, dict):
            raise ApiError(400, "資料格式錯誤")
        m = re.fullmatch(r"/api/(books|categories|tags)/(\d+)", path)
        if m:
            kind, oid = m.group(1), int(m.group(2))
            if kind == "books":
                if method == "GET":
                    found = load_books(db, [oid])
                    if not found:
                        raise ApiError(404, "找不到這筆紀錄")
                    return found[0]
                if method == "PUT":
                    return save_book(db, oid, body)
                if method == "DELETE":
                    if db.execute("DELETE FROM books WHERE id=?", (oid,)).rowcount == 0:
                        raise ApiError(404, "找不到這筆紀錄")
                    return {"ok": True}
            if kind == "categories":
                if method == "PUT":
                    return update_category(db, oid, body)
                if method == "DELETE":
                    return delete_category(db, oid)
            if kind == "tags":
                if method == "PUT":
                    return update_tag(db, oid, body)
                if method == "DELETE":
                    return delete_tag(db, oid)
        routes = {
            ("GET", "/api/meta"): lambda: get_meta(db, bdir),
            ("GET", "/api/books"): lambda: list_books(db, query),
            ("POST", "/api/books"): lambda: save_book(db, None, body),
            ("POST", "/api/dup"): lambda: find_dups(db, body),
            ("POST", "/api/categories"): lambda: create_category(db, body),
            ("POST", "/api/categories/reorder"): lambda: reorder_categories(db, body),
            ("POST", "/api/tags/prune"): lambda: prune_tags(db),
            ("GET", "/api/tagmap"): lambda: list_map(db),
            ("POST", "/api/tagmap"): lambda: set_map(db, body),
            ("POST", "/api/tagmap/delete"): lambda: delete_map(db, body),
            ("POST", "/api/tagmap/resolve"): lambda: resolve_names(db, body),
            ("GET", "/api/bookmarklet"): lambda: bookmarklet(self.server.server_address[1]),
            ("GET", "/api/backups"): lambda: list_backups(bdir),
            ("POST", "/api/backups"): lambda: write_backup(db, bdir),
            ("POST", "/api/backups/open"): lambda: open_folder(bdir),
            ("POST", "/api/import"): lambda: import_data(db, bdir, body),
        }
        fn = routes.get((method, path))
        if not fn:
            raise ApiError(404, "找不到")
        return fn()

    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")

    def do_PUT(self):
        self.handle_any("PUT")

    def do_DELETE(self):
        self.handle_any("DELETE")


def open_folder(path):
    path.mkdir(parents=True, exist_ok=True)
    if hasattr(os, "startfile"):
        os.startfile(str(path))
        return {"ok": True}
    raise ApiError(400, f"請自行開啟資料夾：{path}")


class Server(ThreadingHTTPServer):
    # Windows 上開啟位址重用會讓兩個程式同時佔用同一個埠
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


def main():
    ap = argparse.ArgumentParser(description="erobook 本機紀錄工具")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--data", default=str(ROOT / "data"), help="資料庫所在資料夾")
    ap.add_argument("--backups", default=str(ROOT / "backups"), help="備份輸出資料夾")
    ap.add_argument("--no-browser", action="store_true", help="啟動時不自動開瀏覽器")
    args = ap.parse_args()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace", line_buffering=True)

    url = f"http://127.0.0.1:{args.port}/"
    try:
        server = Server(("127.0.0.1", args.port), Handler)
    except OSError:
        print(f"erobook 已經在執行中：{url}")
        if not args.no_browser:
            webbrowser.open(url)
        return

    data_dir, backup_dir = Path(args.data), Path(args.backups)
    data_dir.mkdir(parents=True, exist_ok=True)
    backup_dir.mkdir(parents=True, exist_ok=True)
    server.db = db_connect(data_dir / "erobook.db")
    server.backup_dir = backup_dir

    made = auto_backup(server.db, backup_dir)
    print(f"erobook 執行中：{url}")
    print(f"資料庫：{data_dir / 'erobook.db'}")
    print(f"備份資料夾：{backup_dir}")
    if made:
        print(f"已自動備份：{made['name']}")
    print("關閉這個視窗即可結束。")
    if not args.no_browser:
        threading.Timer(0.6, webbrowser.open, [url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.db.close()


if __name__ == "__main__":
    main()

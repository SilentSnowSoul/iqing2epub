#!/usr/bin/env python3
"""将 iqing 离线缓存导出为 EPUB。

输入为一台或多台设备的 sdcard 目录 dump，需同时包含
iQing/data/book/（正文与插图）和
DataBackup/apps/in.iqing.app/user_0/user.tar.zst（SQLite 元数据库）。
多台 dump 的书目与章节取并集，重合章节取文件更多的一边。

需要 Python >= 3.14（标准库 compression.zstd）。

用法：
  python iqing2epub.py --dump <sdcard> [--dump <sdcard> ...] --out <dir>
"""

import argparse
import json
import posixpath
import re
import sqlite3
import sys
import tarfile
import time
import zipfile
from html import escape
from pathlib import Path
from xml.etree import ElementTree as ET
from compression.zstd import ZstdFile

DB_TAR = "DataBackup/apps/in.iqing.app/user_0/user.tar.zst"
DB_MEMBER = "in.iqing.app/databases/iqing"
ANDROID_PREFIX = "/storage/emulated/0/"
IMG_EXT = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp"}
IMG_NAME = re.compile(r"([\w-]+\.(?:jpe?g|png|gif|webp))", re.I)
CJK = re.compile(r"[\u3400-\u9fff\u3040-\u30ff]")
# XML 1.0 不允许的控制字符与孤立代理项
CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]")
BAD_NAME = re.compile(r"[\\/:*?\"<>|\x00-\x1f]")

PAGE = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="zh-CN" lang="zh-CN">
<head><meta charset="utf-8"/><title>{title}</title><link rel="stylesheet" type="text/css" href="../style.css"/></head>
<body><section epub:type="chapter"><h1>{title}</h1>
{body}
</section></body></html>"""

COVER_PAGE = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="zh-CN" lang="zh-CN">
<head><meta charset="utf-8"/><title>封面</title><link rel="stylesheet" type="text/css" href="../style.css"/></head>
<body class="cover"><img src="{src}" alt="封面"/></body></html>"""

NAV = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="zh-CN" lang="zh-CN">
<head><meta charset="utf-8"/><title>目录</title><link rel="stylesheet" type="text/css" href="style.css"/></head>
<body><nav epub:type="toc" role="doc-toc" id="toc"><h1>目录</h1>
<ol>
{items}
</ol></nav></body></html>"""

CONTAINER = """<?xml version="1.0" encoding="utf-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>"""

CSS = """body{font-family:"Noto Serif CJK SC","Source Han Serif SC","Songti SC",serif;line-height:1.8;margin:0 .8em}
h1{font-size:1.25em;text-align:center;margin:1.2em 0 1.6em}
h2{font-size:1.1em;margin:1.2em 0 .6em}
p{margin:0 0 .6em;text-indent:2em;text-align:justify}
p.intro{text-indent:0}
.cover{margin:0;padding:0;text-align:center}
.cover img{max-width:100%;max-height:100%}
img.ill{display:block;max-width:100%;height:auto;margin:.8em auto}
dl.info{margin:1em 0}
dl.info dt{font-weight:bold;margin-top:.6em}
dl.info dd{margin:0 0 0 1em}
nav ol{list-style:none;padding-left:1em}"""


def num(name, prefix):
    tail = name[len(prefix):]
    return int(tail) if tail.isdigit() else None


def resolve_sdcard(p):
    p = Path(p).resolve()
    return p / "sdcard" if (p / "sdcard").is_dir() else p


def load_db(sdcard):
    tar = sdcard / DB_TAR
    if not tar.is_file():
        raise FileNotFoundError(f"缺少元数据备份: {tar}")
    with tar.open("rb") as raw, ZstdFile(raw) as zf, tarfile.open(fileobj=zf, mode="r|") as tf:
        for m in tf:
            if m.name.replace("\\", "/").rstrip("/") == DB_MEMBER:
                data = tf.extractfile(m).read()
                break
        else:
            raise FileNotFoundError(f"{tar} 中没有 {DB_MEMBER}")
    con = sqlite3.connect(":memory:")
    con.deserialize(data)
    return con


def merge_meta(dumps):
    meta = {"book": {}, "volume": {}, "chapter": {}}
    for sd in dumps:
        con = load_db(sd)
        con.row_factory = sqlite3.Row
        for table, sql in (("book", "select * from book"), ("volume", "select * from Volume"), ("chapter", "select * from chapter")):
            rows = meta[table]
            for r in con.execute(sql):
                d = dict(r)
                old = rows.get(d["id"])
                if old is None:
                    rows[d["id"]] = d
                else:
                    for k, v in d.items():
                        if v and not old.get(k):
                            old[k] = v
    return meta


def scan(sdcard):
    books = {}
    root = sdcard / "iQing/data/book"
    if not root.is_dir():
        raise FileNotFoundError(f"缺少书目目录: {root}")
    for bdir in root.glob("book*"):
        bid = num(bdir.name, "book")
        if bid is None:
            continue
        b = books.setdefault(bid, {"volumes": {}, "covers": []})
        b["covers"] += [p for p in bdir.iterdir() if p.is_file() and p.suffix.lower().lstrip(".") in IMG_EXT]
        for vdir in bdir.glob("volume*"):
            vid = num(vdir.name, "volume")
            if vid is None:
                continue
            for cdir in vdir.glob("chapter*"):
                cid = num(cdir.name, "chapter")
                if cid is None or not (cdir / "content.json").is_file():
                    continue
                b["volumes"].setdefault(vid, {}).setdefault(cid, []).append((sdcard, cdir))
    return books


def merge_books(dumps):
    merged = {}
    for i, sd in enumerate(dumps):
        for bid, b in scan(sd).items():
            t = merged.setdefault(bid, {"volumes": {}, "covers": [], "sources": set()})
            t["sources"].add(i)
            t["covers"] += b["covers"]
            for vid, chs in b["volumes"].items():
                target = t["volumes"].setdefault(vid, {})
                for cid, cands in chs.items():
                    target.setdefault(cid, []).extend(cands)
    return merged


def is_image_ref(text):
    s = text.strip()
    return bool(s) and len(s) < 200 and bool(IMG_NAME.search(s)) and not CJK.search(s)


def find_image(text, nxt, cdir, sdcard):
    v = text.strip().replace("\\", "/")
    if v.startswith(("http://", "https://")):
        return None
    rel = v.split(ANDROID_PREFIX, 1)[1] if ANDROID_PREFIX in v else v.lstrip("/")
    rel = re.sub(r"/+", "/", rel)
    if rel and not rel.endswith("/") and (sdcard / rel).is_file():
        return sdcard / rel
    # 原始数据里有被截断的路径与裸 <img> 片段，按文件名在章节目录内找
    m = IMG_NAME.search(v) or IMG_NAME.search(nxt)
    if m and (cdir / m.group(1)).is_file():
        return cdir / m.group(1)
    return None


def render_chapter(cdir, sdcard, add_image, problems):
    try:
        blocks = json.loads((cdir / "content.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as e:
        problems.append(f"{cdir.name}: content.json 无法读取（{e}）")
        return ""
    if not isinstance(blocks, list):
        problems.append(f"{cdir.name}: content.json 不是块数组")
        return ""
    parts = []
    skip_next = False
    for i, b in enumerate(blocks):
        if skip_next:
            skip_next = False
            continue
        if not isinstance(b, dict):
            continue
        kind, text = b.get("type"), str(b.get("value") or "")
        nxt = str(blocks[i + 1].get("value") or "") if i + 1 < len(blocks) and isinstance(blocks[i + 1], dict) else ""
        if kind == 1 or (kind == 0 and is_image_ref(text)):
            src = find_image(text, nxt, cdir, sdcard)
            href = add_image(src) if src else None
            if href:
                parts.append(f'<img class="ill" src="{href}" alt="{escape(src.name)}"/>')
            elif src is None:
                problems.append(f"{cdir.name}: 插图缺失 {text.strip()[:60]!r}")
            if kind == 1 and not IMG_NAME.search(text) and is_image_ref(nxt):
                skip_next = True
        elif kind == 0:
            text = CTRL.sub("", text).strip()
            if text:
                parts.append("<p>" + escape(text).replace("\n", "<br/>") + "</p>")
        else:
            problems.append(f"{cdir.name}: 未知块类型 {kind!r}")
    return "\n".join(parts)


def fmt_date(ms):
    try:
        return time.strftime("%Y-%m-%d", time.gmtime(int(ms) / 1000))
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def safe_name(s):
    s = re.sub(r"\s+", " ", BAD_NAME.sub("_", s)).strip(" .")
    return s[:120].rstrip(" .") or "untitled"


def sniff(path):
    with path.open("rb") as f:
        h = f.read(12)
    if h.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if h.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if h[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if h[:4] == b"RIFF" and h[8:12] == b"WEBP":
        return "webp"
    return None


def pick_cover(covers):
    return max(covers, key=lambda p: p.stat().st_size) if covers else None


def chapter_weight(cdir):
    files = [f for f in cdir.iterdir() if f.is_file()]
    return len(files), sum(f.stat().st_size for f in files)


def build_book(bid, b, meta):
    bm = meta["book"].get(bid, {})
    title = (bm.get("title") or "").strip() or f"book{bid}"
    author = (bm.get("author_name") or "").strip()
    problems = []
    if not bm:
        problems.append("元数据库中没有这本书")
    images = {}

    # 源文件扩展名不可信，App 把 WebP 存成了 .jpg/.png
    def add_image(src):
        if src not in images:
            kind = sniff(src)
            if kind is None:
                problems.append(f"无法识别的图片格式 {src.name}")
                return None
            images[src] = (f"images/{len(images) + 1:03d}-{safe_name(src.stem)}.{kind}", IMG_EXT[kind])
        return "../" + images[src][0]

    vols = []
    for vid in b["volumes"]:
        vm = meta["volume"].get(vid, {})
        order = vm.get("volume_order")
        vols.append((order if order is not None else 10**9, vid, vm))
    vols.sort()

    vlist = []
    chapters = []
    for vi, (_, vid, vm) in enumerate(vols, 1):
        rows = []
        for cid, cands in b["volumes"][vid].items():
            cm = meta["chapter"].get(cid, {})
            order = cm.get("chapter_order")
            sdcard, cdir = max(cands, key=lambda c: chapter_weight(c[1]))
            rows.append((order if order is not None else 10**9, cid, cm, sdcard, cdir))
        rows.sort()
        vtitle = (vm.get("title") or "").strip() or f"第{vi}卷"
        entries = []
        for _, cid, cm, sdcard, cdir in rows:
            ctitle = CTRL.sub("", (cm.get("title") or "").strip()) or f"第{len(chapters) + 1}章"
            body = render_chapter(cdir, sdcard, add_image, problems)
            if not body:
                problems.append(f"{cdir.name} {ctitle}: 空章节")
            chapters.append((cid, ctitle, PAGE.format(title=escape(ctitle), body=body)))
            entries.append((ctitle, cid))
        vlist.append((vtitle, entries))

    on_disk = {cid for chs in b["volumes"].values() for cid in chs}
    db_chs = sorted((c for c in meta["chapter"].values() if c.get("book_id") == bid), key=lambda c: (c.get("chapter_order") or 0, c["id"]))
    missing = [c for c in db_chs if c["id"] not in on_disk]

    cover = pick_cover(b["covers"])
    cover_kind = sniff(cover) if cover else None
    if cover and not cover_kind:
        problems.append(f"封面文件损坏，已忽略 {cover.name}")
        cover = None

    return {
        "id": bid, "meta": bm, "title": title, "author": author,
        "cover": cover, "cover_kind": cover_kind, "images": images, "vols": vlist,
        "chapters": chapters, "missing": missing, "problems": problems, "sources": b["sources"],
    }


def opf_doc(book, has_cover, now):
    bm, bid = book["meta"], book["id"]
    title, author = escape(book["title"]), escape(book["author"])
    items = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '<item id="css" href="style.css" media-type="text/css"/>',
    ]
    spine = []
    if has_cover:
        ext = book["cover_kind"]
        items.append(f'<item id="cover-img" href="images/cover.{ext}" media-type="{IMG_EXT[ext]}" properties="cover-image"/>')
        items.append('<item id="cover" href="text/cover.xhtml" media-type="application/xhtml+xml"/>')
        spine.append('<itemref idref="cover"/>')
    items.append('<item id="intro" href="text/intro.xhtml" media-type="application/xhtml+xml"/>')
    spine.append('<itemref idref="intro"/>')
    for n, (arc, mt) in enumerate(book["images"].values(), 1):
        items.append(f'<item id="img{n}" href="{arc}" media-type="{mt}"/>')
    for cid, _, _ in book["chapters"]:
        items.append(f'<item id="c{cid}" href="text/c{cid}.xhtml" media-type="application/xhtml+xml"/>')
        spine.append(f'<itemref idref="c{cid}"/>')

    desc = publisher = source = created = ""
    intro = bm.get("intro") or ""
    press, url = bm.get("press") or "", bm.get("url") or ""
    created_ms = bm.get("created_time")
    if intro:
        desc = f"<dc:description>{escape(CTRL.sub('', intro))}</dc:description>"
    if press:
        publisher = f"<dc:publisher>{escape(press)}</dc:publisher>"
    if url:
        source = f"<dc:source>{escape(url)}</dc:source>"
    if created_ms:
        created = f"<dc:date>{fmt_date(created_ms)}</dc:date>"
    return """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" xml:lang="zh-CN">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:identifier id="bookid">urn:iqing:book:{bid}</dc:identifier>
<dc:title>{title}</dc:title>
{creator}
<dc:language>zh-CN</dc:language>
{created}{publisher}{source}{desc}
<meta property="dcterms:modified">{now}</meta>
{cover_meta}
</metadata>
<manifest>
{items}
</manifest>
<spine toc="ncx">
{spine}
</spine>
</package>""".format(
        bid=bid, title=title,
        creator=f"<dc:creator>{author}</dc:creator>" if author else "",
        created=created, publisher=publisher, source=source, desc=desc, now=now,
        cover_meta='<meta name="cover" content="cover-img"/>' if has_cover else "",
        items="\n".join(items), spine="\n".join(spine),
    )


def intro_doc(book):
    bm = book["meta"]
    count = bm.get("count")
    rows = [
        ("作者", book["author"] or "未知"),
        ("出版社", bm.get("press") or ""),
        ("状态", ("已完结" if bm.get("end") == 1 else "连载中") if bm else ""),
        ("字数", f"{count:,}" if count else ""),
        ("章节", str(len(book["chapters"]))),
        ("创建", fmt_date(bm.get("created_time"))),
        ("更新", fmt_date(bm.get("updated_time"))),
    ]
    dl = "".join(f"<dt>{escape(k)}</dt><dd>{escape(str(v))}</dd>" for k, v in rows if v)
    url = bm.get("url") or ""
    if url:
        dl += f'<dt>来源</dt><dd><a href="{escape(url)}">{escape(url)}</a></dd>'
    intro = escape(CTRL.sub("", bm.get("intro") or "")).replace("\n", "<br/>")
    body = f'<dl class="info">{dl}</dl>' + (f'<h2>简介</h2><p class="intro">{intro}</p>' if intro else "")
    return PAGE.format(title=escape(book["title"]), body=body)


def toc_docs(book):
    vlist = book["vols"]
    if len(vlist) == 1:
        vlist = [(None, vlist[0][1])]
    items, points = [], []
    n = 0
    orders = {}

    # 同一目标的所有 navPoint 必须共用 playOrder
    def navpoint(label, href, inner=""):
        nonlocal n
        n += 1
        if href not in orders:
            orders[href] = len(orders) + 1
        return (
            f'<navPoint id="np{n}" playOrder="{orders[href]}"><navLabel><text>{escape(label)}</text></navLabel>'
            f'<content src="{href}"/>{inner}</navPoint>'
        )

    items.append('<li><a href="text/intro.xhtml">简介</a></li>')
    points.append(navpoint("简介", "text/intro.xhtml"))
    for vtitle, chs in vlist:
        inner_items = "".join(f'<li><a href="text/c{cid}.xhtml">{escape(ct)}</a></li>' for ct, cid in chs)
        inner_points = "".join(navpoint(ct, f"text/c{cid}.xhtml") for ct, cid in chs)
        if vtitle is None:
            items.append(inner_items)
            points.append(inner_points)
        else:
            href = f"text/c{chs[0][1]}.xhtml"
            items.append(f'<li><a href="{href}">{escape(vtitle)}</a><ol>{inner_items}</ol></li>')
            points.append(navpoint(vtitle, href, inner_points))
    uid = f"urn:iqing:book:{book['id']}"
    title = escape(book["title"])
    pts = "".join(points)
    ncx = (
        '<?xml version="1.0" encoding="utf-8"?><ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
        f'<head><meta name="dtb:uid" content="{uid}"/><meta name="dtb:depth" content="2"/>'
        '<meta name="dtb:totalPageCount" content="0"/><meta name="dtb:maxPageNumber" content="0"/></head>'
        f"<docTitle><text>{title}</text></docTitle><navMap>{pts}</navMap></ncx>"
    )
    return NAV.format(items="\n".join(items)), ncx


def verify_epub(path):
    with zipfile.ZipFile(path) as z:
        infos = z.infolist()
        assert infos[0].filename == "mimetype" and infos[0].compress_type == zipfile.ZIP_STORED, "mimetype 必须是首个且不压缩"
        assert z.read("mimetype") == b"application/epub+zip"
        assert z.testzip() is None, "zip 校验失败"
        names = set(z.namelist())
        for name in names:
            if not name.endswith((".xml", ".opf", ".xhtml", ".ncx")):
                continue
            root = ET.fromstring(z.read(name))
            if name.endswith(".opf"):
                continue
            base = Path(name).parent
            for el in root.iter():
                for attr in ("src", "href"):
                    ref = el.get(attr)
                    if not ref or ref.startswith(("http:", "https:", "#")):
                        continue
                    target = posixpath.normpath((base / ref.split("#", 1)[0]).as_posix())
                    assert target in names, f"{name} 引用了不存在的 {target}"
        pkg = ET.fromstring(z.read("OEBPS/content.opf"))
        ns = {"o": "http://www.idpf.org/2007/opf"}
        ids = {i.get("id"): i.get("href") for i in pkg.findall("o:manifest/o:item", ns)}
        assert all("OEBPS/" + h in names for h in ids.values()), "manifest 引用了不存在的文件"
        assert all(r.get("idref") in ids for r in pkg.findall("o:spine/o:itemref", ns)), "spine 引用了未声明的 item"


def write_epub(path, book, now):
    cover = book["cover"]
    nav, ncx = toc_docs(book)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        files = [
            ("META-INF/container.xml", CONTAINER),
            ("OEBPS/content.opf", opf_doc(book, cover is not None, now)),
            ("OEBPS/nav.xhtml", nav),
            ("OEBPS/toc.ncx", ncx),
            ("OEBPS/style.css", CSS),
            ("OEBPS/text/intro.xhtml", intro_doc(book)),
        ]
        cover_arc = None
        if cover is not None:
            ext = book["cover_kind"]
            cover_arc = f"OEBPS/images/cover.{ext}"
            files.append(("OEBPS/text/cover.xhtml", COVER_PAGE.format(src=f"../images/cover.{ext}")))
        for cid, _, html in book["chapters"]:
            files.append((f"OEBPS/text/c{cid}.xhtml", html))
        for arc, data in files:
            z.writestr(arc, data.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
        if cover_arc:
            z.write(cover, cover_arc)
        for src, (arc, _) in book["images"].items():
            z.write(src, "OEBPS/" + arc)
    verify_epub(path)


def write_report(path, results, dumps, elapsed):
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    total_ch = sum(len(r["chapters"]) for r in results)
    total_img = sum(len(r["images"]) + bool(r["cover"]) for r in results)
    both = sum(1 for r in results if len(r["sources"]) > 1)
    lines = [
        "# iqing2epub 导出报告",
        "",
        f"生成时间：{now}，耗时 {elapsed:.1f} s",
        "",
        "## 输入",
        "",
        *[f"- `{d}`" for d in dumps],
        "",
        "## 汇总",
        "",
        f"- 书籍：{len(results)} 本，其中两边都有 {both} 本",
        f"- 章节：{total_ch}，插图：{total_img}",
        f"- 有缺章的书：{sum(1 for r in results if r['missing'])} 本",
        f"- 有其他问题的书：{sum(1 for r in results if r['problems'])} 本",
        "",
    ]
    if any(r["missing"] for r in results):
        lines += ["## 缺章（数据库有记录，但设备上未下载）", ""]
        for r in results:
            if r["missing"]:
                titles = "、".join(c["title"] or f"#{c['id']}" for c in r["missing"][:5])
                more = "…" if len(r["missing"]) > 5 else ""
                lines.append(f"- 《{r['title']}》缺 {len(r['missing'])} 章：{titles}{more}")
        lines.append("")
    if any(r["problems"] for r in results):
        lines += ["## 其他问题", ""]
        for r in results:
            lines += [f"- 《{r['title']}》{p}" for p in r["problems"]]
        lines.append("")
    lines += ["## 明细", "", "| 书名 | 作者 | 卷 | 章 | 图 | 缺章 | 文件 |", "|---|---|---:|---:|---:|---:|---|"]
    for r in results:
        t = r["title"].replace("|", "／")
        a = r["author"].replace("|", "／")
        lines.append(f"| {t} | {a} | {len(r['vols'])} | {len(r['chapters'])} | {len(r['images'])} | {len(r['missing'])} | {r['file']} |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dump", action="append", required=True, type=Path, help="设备 sdcard 目录（或包含 sdcard/ 的目录），可重复")
    ap.add_argument("--out", type=Path, default=Path("output"), help="输出目录，默认 output/")
    ap.add_argument("--only", type=int, action="append", help="只导出指定 book id，可重复")
    a = ap.parse_args(argv)
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")

    dumps = [resolve_sdcard(d) for d in a.dump]
    a.out.mkdir(parents=True, exist_ok=True)
    started = time.time()
    meta = merge_meta(dumps)
    books = merge_books(dumps)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    results, used = [], set()
    ids = sorted(b for b in books if not a.only or b in a.only)
    for i, bid in enumerate(ids, 1):
        book = build_book(bid, books[bid], meta)
        base = safe_name(f"{book['title']} - {book['author']}" if book["author"] else book["title"])
        name = base if base not in used else f"{base} [bid{bid}]"
        used.add(base)
        book["file"] = f"{name}.epub"
        try:
            write_epub(a.out / book["file"], book, now)
        except Exception as e:
            book["problems"].append(f"写入失败：{e!r}")
        results.append(book)
        flag = f"  ⚠ 缺章 {len(book['missing'])}，问题 {len(book['problems'])}" if book["missing"] or book["problems"] else ""
        print(f"[{i}/{len(ids)}] {book['file']}  {len(book['vols'])}卷 {len(book['chapters'])}章 {len(book['images'])}图{flag}")

    write_report(a.out / "report.md", results, dumps, time.time() - started)
    failed = [r for r in results if any(p.startswith("写入失败") for p in r["problems"])]
    print(f"\n完成：{len(results) - len(failed)} 本写入 {a.out}，报告 {a.out / 'report.md'}" + (f"，失败 {len(failed)} 本" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
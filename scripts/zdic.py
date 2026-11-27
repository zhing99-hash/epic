#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""汉典古籍（gj.zdic.net）公版古籍抓取器

用法：
    python scripts/zdic.py discover               # 抓取史部书目清单 -> data/meta/books.json
    python scripts/zdic.py toc <书名>              # 只看某书篇目
    python scripts/zdic.py fetch <书名>            # 抓取该书全部篇目正文
    python scripts/zdic.py fetch <书名> --force    # 忽略已下载文件，全量重抓

设计要点：
- 正文 = 页面中的 <p> 段落，已实测无杂质，无需复杂清洗
- 保留繁体原文（古籍准确性优先），后续层再做繁简映射
- 礼貌延迟 + 指数退避重试（本机网络抖动明显）
- 断点续传：已存在且非空的篇目跳过
"""

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin

sys.stdout.reconfigure(encoding="utf-8")

BASE = "https://gj.zdic.net"
ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = ROOT / "data" / "raw"
META_DIR = ROOT / "data" / "meta"
BOOKS_JSON = META_DIR / "books.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)

NOISE = ("漢典", "汉典", "版權", "版权", "Copyright", "返回", "上一页", "下一页",
         "目錄", "目录", "书架", "書架", "本站", "广告")


def get(url: str, tries: int = 4, timeout: int = 35) -> str:
    last = None
    for i in range(tries):
        try:
            r = SESSION.get(url, timeout=timeout)
            if r.status_code == 200:
                return r.content.decode("utf-8", errors="replace")
            last = f"HTTP {r.status_code}"
        except Exception as exc:
            last = repr(exc)
        if i < tries - 1:
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"抓取失败 {url} -> {last}")


def safe_name(title: str) -> str:
    return re.sub(r'[\\/:*?"<>|\r\n\t]', "_", title).strip()


def discover() -> dict:
    """抓取史部（正史）书目清单，自动翻页"""
    start = f"{BASE}/tags/4/"
    books, seen_href, visited_pages = [], set(), set()
    url, page_no = start, 1

    while url and url not in visited_pages:
        visited_pages.add(url)
        soup = BeautifulSoup(get(url), "lxml")

        for a in soup.find_all("a", href=True):
            href = a["href"]
            if not re.fullmatch(r"/shibu/\d+/?", href) or href in seen_href:
                continue
            title = (a.get("title") or a.get_text(strip=True)).strip()
            if not title:
                continue
            seen_href.add(href)
            books.append({
                "title": title,
                "url": BASE + href,
                "url_path": href,
                "category": "shibu",
            })

        nxt = None
        for a in soup.find_all("a", href=True):
            if a.get_text(strip=True) in ("下一页", "下頁"):
                nxt = urljoin(url, a["href"])
                break
        print(f"  第 {page_no} 页：累计 {len(books)} 部")
        url = nxt
        page_no += 1

    data = {
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "source": start,
        "site": "汉典古籍 gj.zdic.net",
        "count": len(books),
        "books": books,
    }
    META_DIR.mkdir(parents=True, exist_ok=True)
    BOOKS_JSON.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


def load_books() -> dict:
    if not BOOKS_JSON.exists():
        return discover()
    return json.loads(BOOKS_JSON.read_text(encoding="utf-8"))


def resolve_book(name: str) -> dict:
    books = load_books()["books"]
    for b in books:
        if b["title"] == name:
            return b
    cands = [b for b in books if name in b["title"] or b["title"] in name]
    if len(cands) == 1:
        return cands[0]
    raise SystemExit(
        f"未找到书名「{name}」。可用：{', '.join(b['title'] for b in books)}"
    )


def toc(book: dict) -> list:
    """解析书目页的篇目列表。

    注意：汉典目录页的 DOM 顺序不可靠（部分篇目会被推荐区/侧栏挤到末尾，
    例如《史记·五帝本纪》会排在最后）。实测 URL 末段数字与卷次严格同序，
    故按该数字排序，并用「页面顺序 vs id 顺序」的一致性做交叉校验。
    """
    soup = BeautifulSoup(get(book["url"]), "lxml")
    chapters, seen, dom_order = [], set(), []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        m = re.fullmatch(r"/[a-z]+/\d+/(\d+)\.html", href)
        if not m:
            continue
        title = (a.get("title") or a.get_text(strip=True)).strip()
        if not title or "简介" in title or href in seen:
            continue
        seen.add(href)
        dom_order.append(href)
        chapters.append({
            "title": title,
            "url": BASE + href,
            "_article_id": int(m.group(1)),
        })

    chapters.sort(key=lambda c: c["_article_id"])

    id_order = [c["url"] for c in chapters]
    if id_order != dom_order:
        print(f"  [提示] 《{book['title']}》页面顺序与编号顺序不一致，已按编号排序")
        shifted = [c["title"] for c, d in zip(chapters, dom_order) if c["url"] != d]
        if shifted:
            print(f"         受影响篇目 {len(shifted)} 篇，如：{'、'.join(shifted[:3])}")

    for c in chapters:
        c.pop("_article_id")
    return chapters


def clean_text(t: str) -> str:
    return re.sub(r"\s+", " ", t.replace("\u3000", "")).strip()


def chapter_content(html: str):
    """提取正文段落与表格。

    汉典有**两套页面模板**：
    1. 段落模板（史记、汉书、后汉书等）：正文是 <p>，段落完整
    2. 换行模板（三国志等）：正文是纯文本节点，段落靠 <br/><br/> 分隔

    必须优先用 <p>：换行模板的文本里混有校勘注号（如 `[1]`），
    按 <br> 切分会把一整句在注号处切成碎片。实测史记夏本纪用 <br>
    切分得到 95 段碎片，而 <p> 只有 35 个完整段落。
    仅当页面几乎没有 <p> 时才退回 <br> 切分。

    「表」类篇目内容在 <table> 中，单独抽取并以 [TABLE] 标记块保存。
    """
    soup = BeautifulSoup(html, "lxml")

    box = soup.select_one("#jtarticle .article-body") or soup.select_one("#jtarticle")
    scope = box if box else soup

    def usable(t: str) -> bool:
        return (len(t) >= 6
                and re.search(r"[\u4e00-\u9fff]", t) is not None
                and not any(k in t for k in NOISE))

    ps = [clean_text(p.get_text(" ", strip=True)) for p in scope.find_all("p")]
    ps = [t for t in ps if usable(t)]

    if len(ps) >= 3:
        paras = ps
    else:
        if box:
            for br in box.find_all("br"):
                br.replace_with("\n")
            raw = box.get_text("\n")
        else:
            raw = "\n".join(p.get_text(" ") for p in soup.find_all("p"))
        paras = [t for t in (clean_text(x) for x in raw.split("\n")) if usable(t)]

    tables = []
    for tb in soup.find_all("table"):
        rows = []
        for tr in tb.find_all("tr"):
            cells = [clean_text(td.get_text(" ", strip=True))
                     for td in tr.find_all(["td", "th"])]
            if any(cells):
                rows.append(cells)
        if len(rows) >= 2:
            tables.append(rows)

    return paras, tables

    tables = []
    for tb in soup.find_all("table"):
        rows = []
        for tr in tb.find_all("tr"):
            cells = [clean_text(td.get_text(" ", strip=True))
                     for td in tr.find_all(["td", "th"])]
            if any(cells):
                rows.append(cells)
        if len(rows) >= 2:
            tables.append(rows)

    return paras, tables


def render(paras, tables) -> str:
    body = "\n\n".join(paras)
    if tables:
        lines = []
        for i, tb in enumerate(tables, 1):
            lines.append(f"[TABLE {i}]")
            lines.extend("\t".join(r) for r in tb)
            lines.append("[/TABLE]")
        body = (body + "\n\n" if body else "") + "\n".join(lines)
    return body.rstrip() + "\n"


def fetch_book(name: str, force: bool = False, delay: float = 1.2) -> dict:
    book = resolve_book(name)
    chapters = toc(book)
    if not chapters:
        raise SystemExit(f"「{book['title']}」目录页未解析到篇目，可能页面结构变化")

    out_dir = RAW_DIR / safe_name(book["title"])
    out_dir.mkdir(parents=True, exist_ok=True)

    width = max(3, len(str(len(chapters))))
    records, skipped, failed, total_chars = [], 0, [], 0

    for idx, ch in enumerate(chapters, start=1):
        title = safe_name(ch["title"])
        fname = f"{idx:0{width}d}_{title}.txt"
        fpath = out_dir / fname

        if fpath.exists() and fpath.stat().st_size > 0 and not force:
            text = fpath.read_text(encoding="utf-8")
            skipped += 1
            state = "跳过"
        else:
            try:
                paras, tables = chapter_content(get(ch["url"]))
            except Exception as exc:
                failed.append({"seq": idx, "title": ch["title"], "error": str(exc)})
                print(f"  [{idx}/{len(chapters)}] 失败 {ch['title']}: {exc}")
                continue
            text = render(paras, tables)
            if len(re.sub(r"\s", "", text)) < 50:
                failed.append({
                    "seq": idx, "title": ch["title"],
                    "error": "提取为空：疑似页面模板变化或源站缺页",
                })
                print(f"  [{idx}/{len(chapters)}] 空页 {ch['title']}  {ch['url']}")
                time.sleep(delay)
                continue
            fpath.write_text(text, encoding="utf-8")
            state = "完成"
            time.sleep(delay)

        chars = len(re.sub(r"\s", "", text))
        table_rows = sum(len(t.split("\n")) for t in re.findall(r"\[TABLE \d+\]\n(.*?)\n\[/TABLE\]", text, re.S))
        total_chars += chars
        records.append({
            "seq": idx,
            "title": ch["title"],
            "file": fname,
            "url": ch["url"],
            "chars": chars,
            "paras": len([p for p in text.split("\n\n") if p.strip()]),
            "table_rows": table_rows,
        })
        print(f"  [{idx}/{len(chapters)}] {ch['title']}  {chars}字"
              + (f" 含表格{table_rows}行" if table_rows else ""))

    meta = {
        "book": book["title"],
        "source_site": "汉典古籍 gj.zdic.net",
        "source_url": book["url"],
        "license_note": "公版古籍原文，仅用于本地研究与知识图谱构建",
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "chapter_count": len(records),
        "total_chars": total_chars,
        "failed": failed,
        "chapters": records,
    }
    (out_dir / "_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"\n《{book['title']}》：成功 {len(records)} 篇（跳过 {skipped}），"
          f"失败 {len(failed)} 篇，合计 {total_chars:,} 字")
    print(f"输出目录：{out_dir}")
    return meta


def main():
    ap = argparse.ArgumentParser(description="汉典古籍抓取器")
    ap.add_argument("action", choices=["discover", "toc", "fetch", "list"])
    ap.add_argument("book", nargs="?")
    ap.add_argument("--force", action="store_true", help="忽略已下载文件，全量重抓")
    ap.add_argument("--delay", type=float, default=1.2, help="请求间隔秒数")
    args = ap.parse_args()

    if args.action == "discover":
        d = discover()
        print(f"史部书目 {d['count']} 部 -> {BOOKS_JSON}")
        for i, b in enumerate(d["books"], 1):
            print(f"  {i:2d}. {b['title']}  {b['url']}")
    elif args.action == "list":
        for i, b in enumerate(load_books()["books"], 1):
            print(f"  {i:2d}. {b['title']}  {b['url']}")
    elif args.action == "toc":
        if not args.book:
            raise SystemExit("需要指定书名")
        book = resolve_book(args.book)
        chs = toc(book)
        print(f"《{book['title']}》共 {len(chs)} 篇")
        for i, c in enumerate(chs, 1):
            print(f"  {i:3d}. {c['title']}")
    elif args.action == "fetch":
        if not args.book:
            raise SystemExit("需要指定书名")
        fetch_book(args.book, force=args.force, delay=args.delay)


if __name__ == "__main__":
    main()

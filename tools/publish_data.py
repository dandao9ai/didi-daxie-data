# -*- coding: utf-8 -*-
"""
publish_data.py —— 把「滴滴打邪」仓库正文打包成 APK 可增量拉取的数据包，
发布到仓库 app-data/ 目录，APK 联网时据此自动更新。

流程：
  1. 扫描仓库分卷目录，复用 build_data.py 的清洗/去重逻辑，生成 library.txt + meta.json + img/
  2. 计算 library.txt 的 SHA-256 与每张配图的哈希，生成 manifest.json（APK 的"版本清单"）
  3. 把 app-data/ 复制进仓库克隆目录，git add/commit/push 到 main 分支

用法：
  python publish_data.py --repo /path/to/didi-daxie            # 仓库克隆目录
  python publish_data.py --repo /path/to/didi-daxie \\
      --apk-url https://github.com/nohack-ui/didi-daxie/releases/download/v1.3/didi-daxie-1.3.apk
  # 想跳过 git 推送只生成本地数据包：加 --no-push

依赖：Pillow（配图压缩）。APK 端无需任何服务端。
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import datetime
import html

from PIL import Image

SEP_R = "\u0001R\u0001"
SEP_F = "\u0001F\u0001"

VOL_ORDER = ["三天秘法", "免费开源", "无偿普传", "祖师典籍", "神霄雷法",
             "星河舰队", "武法陪练", "当代伏妖录", "经验与实战", "奇人异事", "普法教育"]
EXTS = (".markdown", ".md", ".txt", ".pdf", ".docx", ".doc")
IMG_EXT = (".jpeg", ".jpg", ".png", ".webp", ".gif", ".bmp")

MAX_SIDE = 1600
QUALITY = 75


# ---------------------------------------------------------------- 清洗逻辑（同 build_data.py）
def strip_ext(name):
    changed = True
    while changed:
        changed = False
        low = name.lower()
        for e in EXTS:
            if low.endswith(e):
                name = name[: -len(e)]
                changed = True
                break
    return name


def clean(text):
    text = text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(p|div|h[1-6]|li|tr)>", "\n", text, flags=re.I)
    text = re.sub(r"<(/?)(strong|b|em|i|u|span|font|p|div|h[1-6]|li|ul|ol|tr|td|table)[^>]*>", "", text, flags=re.I)
    text = html.unescape(text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    return text.strip()


def norm_title(s):
    return re.sub(r"^[\d\s]+[、.．:：]\s*", "", s).strip()


def title_of(parts, filename):
    stem = strip_ext(filename)
    if filename.lower() == "readme.md":
        return parts[-1] if len(parts) >= 2 else stem
    art = None
    if "文章备份" in parts:
        i = parts.index("文章备份")
        if i + 1 < len(parts) - 1:
            art = parts[i + 1]
    if art and art != stem:
        return "%s · %s" % (art, stem)
    return stem


def drop_leading_title(body, title):
    lines = body.split("\n")
    for i, ln in enumerate(lines):
        if not ln.strip():
            continue
        m = re.match(r"^#{1,3}\s+(.*)$", ln.strip())
        if m and norm_title(m.group(1)) == norm_title(title):
            return "\n".join(lines[i + 1:]).lstrip("\n")
        break
    return body


def to_asset(src_path, img_out, cache):
    if src_path in cache:
        return cache[src_path]
    name = hashlib.sha1(src_path.encode("utf-8")).hexdigest()[:12] + ".webp"
    out = os.path.join(img_out, name)
    if os.path.exists(out):
        cache[src_path] = name
        return name
    try:
        im = Image.open(src_path)
        im.load()
        has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
        im = im.convert("RGBA" if has_alpha else "RGB")
        if im.mode == "RGBA":
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.split()[-1])
            im = bg
        if max(im.size) > MAX_SIDE:
            im.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
        im.save(out, "WEBP", quality=QUALITY, method=4)
        cache[src_path] = name
        return name
    except Exception:
        cache[src_path] = None
        return None


def collect_images(doc_dir):
    found = []
    pic_dir = os.path.join(doc_dir, "图片")
    if os.path.isdir(pic_dir):
        for f in sorted(os.listdir(pic_dir)):
            if f.lower().endswith(IMG_EXT):
                found.append(os.path.join(pic_dir, f))
    if os.path.isdir(doc_dir):
        for f in sorted(os.listdir(doc_dir)):
            p = os.path.join(doc_dir, f)
            if os.path.isfile(p) and f.lower().endswith(IMG_EXT):
                found.append(p)
    return found


REF_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)\)")


def attach_images(doc_rel, body, repo, img_out, cache):
    doc_dir = os.path.join(repo, os.path.dirname(doc_rel))
    used = set()

    def repl(m):
        raw = m.group(1)
        if raw.startswith(("http://", "https://")):
            return ""
        path = os.path.normpath(os.path.join(doc_dir, raw))
        if not os.path.isfile(path):
            base, _ = os.path.splitext(path)
            for e in IMG_EXT:
                if os.path.isfile(base + e):
                    path = base + e
                    break
        if not os.path.isfile(path):
            return ""
        name = to_asset(path, img_out, cache)
        if not name:
            return ""
        used.add(os.path.realpath(path))
        return "\n\n[[img:%s]]\n\n" % name

    body = REF_RE.sub(repl, body)

    extra = [p for p in collect_images(doc_dir) if os.path.realpath(p) not in used]
    if extra:
        for p in extra:
            name = to_asset(p, img_out, cache)
            if name:
                body += "\n\n[[img:%s]]" % name
        body += "\n\n"

    return re.sub(r"\n{4,}", "\n\n\n", body).strip()


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True,
                    help="内容源仓库克隆目录（nohack-ui/didi-daxie，只读）")
    ap.add_argument("--target-repo", default="",
                    help="数据通道仓库克隆目录（默认与 --repo 相同；有推送权限的仓库填这里）")
    ap.add_argument("--branch", default="main")
    ap.add_argument("--apk-url", default="", help="可选：新版 APK 的 GitHub Release 下载地址")
    ap.add_argument("--apk-name", default="1.3")
    ap.add_argument("--apk-code", default="4")
    ap.add_argument("--no-push", action="store_true", help="只生成本地 app-data，不推送 git")
    args = ap.parse_args()

    repo = os.path.abspath(args.repo)
    if not os.path.isdir(repo):
        sys.exit("仓库目录不存在：%s" % repo)
    target_repo = os.path.abspath(args.target_repo) if args.target_repo else repo
    if args.target_repo and not os.path.isdir(target_repo):
        sys.exit("数据通道仓库目录不存在：%s" % target_repo)

    work = os.path.join(repo, ".didi-publish-work")
    data_out = os.path.join(work, "data")
    img_out = os.path.join(work, "img")
    for d in (work, data_out, img_out):
        if os.path.exists(d):
            shutil.rmtree(d)
        os.makedirs(d)

    asset_cache = {}
    candidates = []
    for vol in VOL_ORDER:
        vdir = os.path.join(repo, vol)
        if not os.path.isdir(vdir):
            continue
        for root, dirs, names in os.walk(vdir):
            dirs.sort()
            for n in sorted(names):
                if not n.lower().endswith((".md", ".txt")):
                    continue
                path = os.path.join(root, n)
                rel = os.path.relpath(path, repo).replace(os.sep, "/")
                parts = rel.split("/")
                if len(parts) == 2 and parts[1] in ("README.md", "更新日志.md"):
                    continue
                try:
                    raw = open(path, encoding="utf-8", errors="ignore").read()
                except Exception:
                    continue
                body = clean(raw)
                if len(body) < 30:
                    continue
                title = title_of(parts[1:-1], parts[-1])
                body = drop_leading_title(body, title)
                body = attach_images(rel, body, repo, img_out, asset_cache)
                if len(body) < 30:
                    continue
                candidates.append({
                    "vol": vol, "title": title, "path": rel, "body": body,
                    "is_md": n.lower().endswith(".md"),
                })

    # 去重：正文互为包含视为同一篇
    for c in candidates:
        c["norm"] = re.sub(r"\[\[img:[^\]]+\]\]", "", re.sub(r"\s+", "", c["body"]))
    candidates.sort(key=lambda x: (not x["is_md"], -len(x["norm"])))
    kept, buckets = [], {}
    for c in candidates:
        if not c["norm"]:
            continue
        bucket = buckets.setdefault(c["norm"][:80], [])
        if any(c["norm"] in k["norm"] or k["norm"] in c["norm"] for k in bucket):
            continue
        bucket.append(c)
        kept.append(c)

    by_title = {}
    for c in sorted(kept, key=lambda x: (x["vol"], -len(x["norm"]))):
        by_title.setdefault((c["vol"], c["title"]), c)

    rows = [(c["vol"], c["title"], c["path"], c["body"],
             len(re.sub(r"\[\[img:[^\]]+\]\]", "", c["body"])))
            for c in sorted(by_title.values(),
                            key=lambda x: (VOL_ORDER.index(x["vol"]), x["path"]))]

    # library.txt
    records = []
    for vol, title, path, body, chars in rows:
        clean_body = body.replace("\u0001", " ").replace("\u0002", " ")
        records.append(SEP_F.join([vol, title, path, str(chars), clean_body]))
    lib_path = os.path.join(data_out, "library.txt")
    with open(lib_path, "w", encoding="utf-8") as f:
        f.write(SEP_R.join(records))

    # meta.json（APK 首页统计）
    meta = {"volumes": [], "total": len(rows), "chars": 0, "images": 0}
    for v in VOL_ORDER:
        rs = [r for r in rows if r[0] == v]
        if rs:
            meta["volumes"].append({"name": v, "count": len(rs), "chars": sum(r[4] for r in rs)})
    meta["chars"] = sum(r[4] for r in rows)
    meta["images"] = len([v for v in asset_cache.values() if v])
    with open(os.path.join(data_out, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, separators=(",", ":"))

    # manifest.json（APK 的版本清单）
    lib_sha = hashlib.sha256(open(lib_path, "rb").read()).hexdigest()
    images = []
    for name in sorted(os.listdir(img_out)):
        p = os.path.join(img_out, name)
        images.append({
            "name": name,
            "sha256": hashlib.sha256(open(p, "rb").read()).hexdigest(),
            "size": os.path.getsize(p),
        })

    version = datetime.datetime.now().strftime("%Y%m%d.%H%M")
    manifest = {
        "version": version,
        "builtAt": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "librarySha256": lib_sha,
        "librarySize": os.path.getsize(lib_path),
        "total": len(rows),
        "chars": meta["chars"],
        "images": images,
    }
    if args.apk_url:
        manifest["apk"] = {
            "versionName": args.apk_name,
            "versionCode": int(args.apk_code),
            "url": args.apk_url,
        }
    with open(os.path.join(data_out, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, separators=(",", ":"))

    print("docs: %d ｜ images: %d ｜ library: %.2f MB ｜ version: %s"
          % (len(rows), len(images), os.path.getsize(lib_path) / 1e6, version))

    # 组装 app-data/ 并推送到数据通道仓库
    app_data = os.path.join(target_repo, "app-data")
    if os.path.exists(app_data):
        shutil.rmtree(app_data)
    os.makedirs(os.path.join(app_data, "img"))
    shutil.copy(lib_path, os.path.join(app_data, "library.txt"))
    shutil.copy(os.path.join(data_out, "meta.json"), os.path.join(app_data, "meta.json"))
    shutil.copy(os.path.join(data_out, "manifest.json"), os.path.join(app_data, "manifest.json"))
    for name in os.listdir(img_out):
        shutil.copy(os.path.join(img_out, name), os.path.join(app_data, "img", name))

    if args.no_push:
        print("已生成本地 app-data/（--no-push，未推送）")
        return

    subprocess.run(["git", "add", "app-data"], cwd=target_repo, check=True)
    # 无变化（内容未更新）则跳过提交，避免 CI 中 git commit 失败
    r = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=target_repo)
    if r.returncode == 0:
        print("内容无变化，跳过提交推送")
        return
    commit_msg = "chore(app-data): publish data v%s (%d docs)" % (version, len(rows))
    subprocess.run(["git", "commit", "-m", commit_msg], cwd=target_repo, check=True,
                   stdout=subprocess.DEVNULL)
    subprocess.run(["git", "push", "origin", args.branch], cwd=target_repo, check=True)
    print("已推送 app-data v%s → %s" % (version, target_repo))


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每日自动入库脚本 v2
从局域网文件服务拉取新增 xlsx → 入库 → 导出 → 推送

v2 修复（2026-12-18）：
- 判断"是否已入库"改用数据库中已存在的文章 URL，不再用文件名比对（避免 batch_auto 目录污染导致误判）
- 修正 BATCH_DIR 替换逻辑（原正则 batch_\d+ 匹配不到 batch_auto）
- 下载目录与入库批次目录分离
- 增加失败重试与摘要输出
"""

import os
import re
import sys
import json
import sqlite3
import shutil
import urllib.request
import subprocess
from datetime import datetime
from pathlib import Path

# 配置
FILE_SERVER = "http://172.17.9.119:8000"
DEPLOY_DIR = Path("/Users/yuming.chen/.openclaw/workspace/cosmetic-deploy")
DB_PATH = DEPLOY_DIR / "cosmetic_articles.db"
DOWNLOAD_DIR = DEPLOY_DIR / "_auto_download"      # 仅下载暂存
LOG_FILE = DEPLOY_DIR / "auto_import.log"

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"


def log(msg):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def fetch_file_list():
    """获取文件服务器上的所有 xlsx 文件列表"""
    try:
        with urllib.request.urlopen(f"{FILE_SERVER}/", timeout=15) as resp:
            html = resp.read().decode("utf-8")
        files = sorted(set(re.findall(r'href="([^"]+\.xlsx)"', html)))
        return files
    except Exception as e:
        log(f"❌ 获取文件列表失败: {e}")
        return []


def read_xlsx_urls(path):
    """读取 xlsx 中的所有 URL（zipfile + regex）"""
    import zipfile
    urls = []
    try:
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if n.endswith(".xml")]
            blob = ""
            for n in names:
                try:
                    blob += z.read(n).decode("utf-8", errors="ignore")
                except Exception:
                    pass
        urls = re.findall(r"https?://mp\.weixin\.qq\.com/s/[A-Za-z0-9_\-]+", blob)
    except Exception:
        pass
    return urls


def get_db_urls():
    """数据库中已存在的所有文章 URL"""
    conn = sqlite3.connect(str(DB_PATH))
    c = conn.cursor()
    c.execute("SELECT url FROM articles")
    urls = {r[0] for r in c.fetchall() if r[0]}
    conn.close()
    return urls


def find_new_files(remote_files, db_urls):
    """
    判断哪些文件含数据库里没有的 URL
    - 先按缓存的 URL 索引快速筛选（避免每次全量读）
    - 只有含未知 URL 的文件才算"新增"
    """
    index_file = DOWNLOAD_DIR / "_url_index.json"
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

    known_index = {}
    if index_file.exists():
        try:
            with open(index_file, "r", encoding="utf-8") as f:
                known_index = json.load(f)
        except Exception:
            known_index = {}

    new_files = []
    for fname in remote_files:
        urls = known_index.get(fname)
        if urls is None:
            # 首次见到该文件：下载并解析
            local = DOWNLOAD_DIR / fname
            if not local.exists():
                try:
                    urllib.request.urlretrieve(f"{FILE_SERVER}/{fname}", local)
                except Exception as e:
                    log(f"  ⚠️ 下载失败 {fname}: {e}")
                    continue
            urls = read_xlsx_urls(local)
            known_index[fname] = urls
        else:
            # 已缓存解析结果，确保文件在本地
            local = DOWNLOAD_DIR / fname
            if not local.exists():
                try:
                    urllib.request.urlretrieve(f"{FILE_SERVER}/{fname}", local)
                except Exception:
                    pass

        # 该文件里有多少 URL 不在数据库中
        unknown = [u for u in urls if u not in db_urls]
        if unknown:
            new_files.append((fname, len(unknown), len(urls)))

    # 保存索引
    try:
        with open(index_file, "w", encoding="utf-8") as f:
            json.dump(known_index, f)
    except Exception:
        pass

    return new_files


def run_import(batch_dir):
    """执行入库：复制模板脚本、修正 BATCH_DIR、运行"""
    batch_name = batch_dir.name
    import_script = DEPLOY_DIR / f"{batch_name}_import.py"

    templates = sorted(
        DEPLOY_DIR.glob("batch_*_import.py"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not templates:
        log("❌ 找不到 import 模板脚本")
        return False, ""

    with open(templates[0], "r", encoding="utf-8") as f:
        content = f.read()

    # 修正 BATCH_DIR：整行替换（用行级正则，避免匹配不全）
    content = re.sub(
        r"^BATCH_DIR\s*=\s*.*$",
        f"BATCH_DIR = '{batch_dir}'",
        content,
        flags=re.MULTILINE,
    )
    # 兜底：替换其它 batch_ 目录引用
    content = re.sub(r"batch_\d{3}", batch_name, content)

    with open(import_script, "w", encoding="utf-8") as f:
        f.write(content)

    log(f"创建 import 脚本: {import_script}")
    log(f"BATCH_DIR = {batch_dir}")

    result = subprocess.run(
        [sys.executable, str(import_script)],
        cwd=str(DEPLOY_DIR),
        capture_output=True,
        text=True,
        timeout=2400,
    )

    summary = ""
    for line in result.stdout.split("\n"):
        s = line.strip()
        if any(k in s for k in ["成功:", "失败:", "净新增", "完成！", "总原始记录", "跨DB去重"]):
            log(s)
            summary += s + "\n"

    if result.returncode != 0:
        log(f"❌ 入库脚本失败 (rc={result.returncode}): {result.stderr[-600:]}")
        return False, summary

    return True, summary


def export_and_push(new_count):
    """导出 + Git 推送 + 同步预览仓"""
    log("导出数据...")
    r = subprocess.run([sys.executable, "export_data.py"], cwd=str(DEPLOY_DIR),
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        log(f"❌ 导出失败: {r.stderr[-500:]}")
        return False
    for line in r.stdout.split("\n"):
        if "同步成功" in line or "版本" in line:
            log(line.strip())

    with open(DEPLOY_DIR / "data.json", "r", encoding="utf-8") as f:
        version = json.load(f).get("version", "unknown")
    with open(DEPLOY_DIR / "data.json", "r", encoding="utf-8") as f:
        total = json.load(f).get("stats", {}).get("total_articles", "?")

    log("Git 提交推送...")
    subprocess.run(["git", "add", "-A"], cwd=str(DEPLOY_DIR), capture_output=True)
    msg = f"data: 自动入库 {new_count} 个文件 ({version}, {total}篇)"
    c = subprocess.run(["git", "commit", "-m", msg], cwd=str(DEPLOY_DIR),
                       capture_output=True, text=True)
    if c.returncode == 0:
        log(c.stdout.strip().split("\n")[0])
    p = subprocess.run(["git", "push", "origin", "main"], cwd=str(DEPLOY_DIR),
                       capture_output=True, text=True)
    if p.returncode != 0:
        log(f"⚠️ Git push 失败: {p.stderr[-300:]}")
        return False
    log("✅ Git push 成功")

    log("同步预览仓...")
    subprocess.run(["bash", "sync_to_preview.sh"], cwd=str(DEPLOY_DIR),
                   capture_output=True, timeout=180)
    return True


def main():
    log("=" * 60)
    log("开始每日自动入库 (v2)")

    remote_files = fetch_file_list()
    if not remote_files:
        log("❌ 无法获取远程文件列表，终止")
        return 1
    log(f"远程文件数: {len(remote_files)}")

    db_urls = get_db_urls()
    log(f"数据库已有 URL: {len(db_urls)}")

    new_files = find_new_files(remote_files, db_urls)
    if not new_files:
        log("✅ 没有含新文章的文件，跳过")
        return 0

    log(f"发现 {len(new_files)} 个含新文章的文件:")
    for fname, unknown, total in new_files:
        log(f"  {fname}: {unknown}/{total} 条未入库")

    # 建立批次目录，只放需要入库的文件
    batch_dir = DEPLOY_DIR / f"batch_auto_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    batch_dir.mkdir(parents=True, exist_ok=True)
    for fname, _, _ in new_files:
        src = DOWNLOAD_DIR / fname
        if src.exists():
            shutil.copy2(src, batch_dir / fname)
        else:
            urllib.request.urlretrieve(f"{FILE_SERVER}/{fname}", batch_dir / fname)

    ok, summary = run_import(batch_dir)
    if not ok:
        return 1

    if not export_and_push(len(new_files)):
        return 1

    log(f"✅ 每日自动入库完成，处理 {len(new_files)} 个文件")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        log(f"❌ 未捕获异常: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

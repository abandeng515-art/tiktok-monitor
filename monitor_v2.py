#!/usr/bin/env python3
"""TikTok 监控 v2：对标账号 + SEO搜索 + 风险标记"""

import json
import sqlite3
import time
import logging
import re
import csv
from datetime import datetime
from pathlib import Path

import requests

try:
    import openpyxl
    HAS_OPENPYXL = True
except ImportError:
    HAS_OPENPYXL = False

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

CONFIG_PATH = Path(__file__).parent / "config.json"
DB_PATH     = Path(__file__).parent / "downloaded_v2.db"

CATEGORY_LABELS = {
    "republican": "政治类/共和党",
    "fdt":        "政治类/FDT",
    "democrat":   "政治类/民主党",
    "humor":      "搞笑类",
}


# ── 配置 ─────────────────────────────────────────────────────────────────────

def load_config() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


# ── 数据库 ────────────────────────────────────────────────────────────────────

def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS downloaded (
            video_id      TEXT PRIMARY KEY,
            account       TEXT,
            play_count    INTEGER,
            download_time TEXT,
            file_path     TEXT,
            has_instagram INTEGER DEFAULT 0
        )
    """)
    conn.commit()
    return conn


def is_downloaded(conn: sqlite3.Connection, video_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM downloaded WHERE video_id = ?", (video_id,)
    ).fetchone() is not None


def mark_downloaded(conn, video_id, account, play_count, file_path, has_instagram=0):
    conn.execute(
        "INSERT OR IGNORE INTO downloaded VALUES (?,?,?,?,?,?)",
        (video_id, account, play_count, datetime.now().isoformat(), file_path, has_instagram),
    )
    conn.commit()


# ── 文件夹分级 ────────────────────────────────────────────────────────────────

def tier_folder(plays: int, cfg: dict) -> str:
    t    = cfg.get("play_count_tiers", {})
    high = t.get("tier_high", 100_000)
    mid  = t.get("tier_mid",   50_000)
    low  = t.get("tier_low_min", 2_000)
    if plays >= high:
        return f"爆款_{high // 1000}K+"
    if plays >= mid:
        return f"潜力_{mid // 1000}K-{high // 1000}K"
    if plays >= low:
        return f"普通_{low // 1000}K-{mid // 1000}K"
    return "低播_互动达标"


# ── 工具函数 ──────────────────────────────────────────────────────────────────

def safe_filename(text: str, max_len: int = 40) -> str:
    return re.sub(r'[\\/:*?"<>|#%&{}]', "", text).strip()[:max_len]


def get_play_count(video: dict) -> int:
    stats = video.get("statistics") or {}
    for key in ("play_count", "playCount", "videoPlayCount"):
        v = stats.get(key)
        if v:
            return int(v)
    return int(video.get("play_count", 0) or 0)


def get_engagement_rate(video: dict) -> float:
    plays = get_play_count(video)
    if plays == 0:
        return 0.0
    stats = video.get("statistics") or {}
    likes    = int(stats.get("digg_count",    0) or 0)
    comments = int(stats.get("comment_count", 0) or 0)
    return (likes + comments) / plays


def get_best_url(video: dict) -> str:
    v = video.get("video") or {}
    for br in (v.get("bit_rate") or []):
        if "1080" in (br.get("gear_name") or ""):
            urls = (br.get("play_addr") or {}).get("url_list") or []
            if urls:
                return urls[0]
    for field in ("download_no_watermark_addr", "download_addr", "play_addr"):
        urls = (v.get(field) or {}).get("url_list") or []
        if urls:
            return urls[0]
    return ""


def check_instagram(video: dict) -> bool:
    author = video.get("author") or {}
    if author.get("ins_id"):
        return True
    sig = author.get("signature", "") or ""
    if re.search(r"instagram|ig\.me|instagr\.am", sig, re.IGNORECASE):
        return True
    return False


# ── TikHub API ────────────────────────────────────────────────────────────────

class TikHubClient:
    BASE = "https://api.tikhub.io"

    def __init__(self, api_key: str):
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {api_key}"

    def _get(self, path: str, params: dict) -> dict:
        for attempt in range(3):
            try:
                r = self.s.get(f"{self.BASE}{path}", params=params, timeout=30)
                r.raise_for_status()
                return r.json()
            except Exception as e:
                if attempt < 2:
                    log.warning(f"  重试 {attempt+1}/3: {e}")
                    time.sleep(3)
                else:
                    log.error(f"  请求失败 {path}: {e}")
        return {}

    def get_user_videos(self, username: str, count: int = 30) -> list:
        data = self._get(
            "/api/v1/tiktok/app/v3/fetch_user_post_videos",
            {"unique_id": username.lstrip("@"), "count": count, "sort_type": 0},
        )
        return data.get("data", {}).get("aweme_list", []) or []

    def search_videos(self, keyword: str, count: int = 30) -> list:
        data = self._get(
            "/api/v1/tiktok/app/v3/fetch_video_search_result",
            {"keyword": keyword, "count": count, "sort_type": 0, "publish_time": 1},
        )
        return data.get("data", {}).get("aweme_list", []) or []


# ── 下载 ──────────────────────────────────────────────────────────────────────

def download_video(url: str, path: Path) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        r = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.tiktok.com/"},
            stream=True,
            timeout=120,
        )
        r.raise_for_status()
        with open(path, "wb") as f:
            for chunk in r.iter_content(1024 * 512):
                if chunk:
                    f.write(chunk)
        if path.stat().st_size < 1000:
            path.unlink()
            return False
        return True
    except Exception as e:
        log.error(f"  下载失败: {e}")
        if path.exists():
            path.unlink()
        return False


# ── 风险报告 ──────────────────────────────────────────────────────────────────

RISK_FIELDS = ["账号ID", "风险类型", "检测时间", "视频文件路径", "人工复核结果"]


def save_risk_report(risks: list, base_dir: Path, run_date: str):
    if not risks:
        return
    report_dir = base_dir / run_date / "风险标记"
    report_dir.mkdir(parents=True, exist_ok=True)

    csv_path = report_dir / "risk_report.csv"
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=RISK_FIELDS)
        writer.writeheader()
        writer.writerows(risks)
    log.info(f"  CSV 报告: {csv_path}")

    if HAS_OPENPYXL:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "风险标记"
        ws.append(RISK_FIELDS)
        for risk in risks:
            ws.append([risk.get(h, "") for h in RISK_FIELDS])
        for col in ws.columns:
            width = max(len(str(cell.value or "")) for cell in col)
            ws.column_dimensions[col[0].column_letter].width = min(width + 4, 60)
        xlsx_path = report_dir / "risk_report.xlsx"
        wb.save(xlsx_path)
        log.info(f"  Excel 报告: {xlsx_path}")


# ── 对标账号监控 ──────────────────────────────────────────────────────────────

def run_accounts(cfg: dict, conn: sqlite3.Connection, cutoff: int, run_date: str, risks: list):
    client    = TikHubClient(cfg["api_key"])
    base_dir  = Path(cfg["download_dir"])
    accounts  = cfg.get("accounts", {})
    tiers_cfg = cfg.get("play_count_tiers", {})
    low_min   = tiers_cfg.get("tier_low_min", 2_000)
    low_rate  = tiers_cfg.get("tier_low_engagement_min_rate", 0.01)

    # 兼容旧版 accounts 为数组的格式
    if isinstance(accounts, list):
        accounts = {"humor": accounts}

    for category, account_list in accounts.items():
        cat_folder = CATEGORY_LABELS.get(category, category)
        for account in account_list:
            log.info(f"▶ {account}  [{cat_folder}]")
            videos = client.get_user_videos(account, count=cfg.get("videos_per_check", 30))
            if not videos:
                log.warning("  没有获取到视频，跳过")
                time.sleep(2)
                continue

            new_count = 0
            for video in videos:
                vid_id = video.get("aweme_id", "")
                if not vid_id or is_downloaded(conn, vid_id):
                    continue

                ts = video.get("create_time", 0)
                if ts < cutoff:
                    continue

                plays = get_play_count(video)
                if plays < low_min and get_engagement_rate(video) < low_rate:
                    continue

                url = get_best_url(video)
                if not url:
                    continue

                acct     = account.lstrip("@")
                date_str = datetime.fromtimestamp(ts).strftime("%Y%m%d")
                desc     = safe_filename(video.get("desc", "") or "")
                fname    = f"{date_str}_{acct}" + (f"_{desc}" if desc else "") + f"_{vid_id}.mp4"
                folder   = tier_folder(plays, cfg)
                save_path = base_dir / run_date / cat_folder / folder / fname

                log.info(f"  下载: {fname[:55]}  播放={plays:,}")

                if download_video(url, save_path):
                    ig_flag = check_instagram(video)
                    mark_downloaded(conn, vid_id, account, plays, str(save_path), int(ig_flag))
                    new_count += 1
                    suffix = "  ⚠️  Instagram账号，已加入风险报告" if ig_flag else ""
                    log.info(f"  ✓ 已保存{suffix}")
                    if ig_flag:
                        risks.append({
                            "账号ID":    acct,
                            "风险类型":  "Instagram账号关联",
                            "检测时间":  datetime.now().strftime("%Y-%m-%d %H:%M"),
                            "视频文件路径": str(save_path),
                            "人工复核结果": "",
                        })
                else:
                    log.warning("  ✗ 下载失败")

                time.sleep(1)

            log.info(f"  新增 {new_count} 个视频")
            time.sleep(3)


# ── SEO 关键词搜索 ────────────────────────────────────────────────────────────

def run_seo(cfg: dict, conn: sqlite3.Connection, cutoff: int, run_date: str, risks: list):
    keywords = cfg.get("seo_keywords", [])
    if not keywords:
        return

    client   = TikHubClient(cfg["api_key"])
    base_dir = Path(cfg["download_dir"])
    seo_min  = cfg.get("seo_min_play_count", 50_000)

    log.info(f"── SEO 搜索，{len(keywords)} 个关键词，门槛 {seo_min:,} 播放 ──")

    for keyword in keywords:
        log.info(f"▶ 搜索: {keyword}")
        videos = client.search_videos(keyword, count=cfg.get("videos_per_check", 30))
        if not videos:
            log.warning("  没有搜索结果，跳过")
            time.sleep(2)
            continue

        folder_name = keyword.replace(" ", "_")
        new_count   = 0

        for video in videos:
            vid_id = video.get("aweme_id", "")
            if not vid_id or is_downloaded(conn, vid_id):
                continue

            ts = video.get("create_time", 0)
            if ts < cutoff:
                continue

            plays = get_play_count(video)
            if plays < seo_min:
                continue

            url = get_best_url(video)
            if not url:
                continue

            author   = (video.get("author") or {}).get("unique_id", "unknown")
            date_str = datetime.fromtimestamp(ts).strftime("%Y%m%d")
            desc     = safe_filename(video.get("desc", "") or "")
            fname    = f"{date_str}_{author}" + (f"_{desc}" if desc else "") + f"_{vid_id}.mp4"
            save_path = base_dir / run_date / "SEO搜索" / folder_name / fname

            log.info(f"  下载: {fname[:55]}  播放={plays:,}")

            if download_video(url, save_path):
                ig_flag = check_instagram(video)
                mark_downloaded(conn, vid_id, f"seo:{keyword}", plays, str(save_path), int(ig_flag))
                new_count += 1
                suffix = "  ⚠️  Instagram账号，已加入风险报告" if ig_flag else ""
                log.info(f"  ✓ 已保存{suffix}")
                if ig_flag:
                    risks.append({
                        "账号ID":    author,
                        "风险类型":  "Instagram账号关联",
                        "检测时间":  datetime.now().strftime("%Y-%m-%d %H:%M"),
                        "视频文件路径": str(save_path),
                        "人工复核结果": "",
                    })
            else:
                log.warning("  ✗ 下载失败")

            time.sleep(1)

        log.info(f"  [{keyword}] 新增 {new_count} 个")
        time.sleep(3)


# ── 入口 ──────────────────────────────────────────────────────────────────────

def main():
    cfg        = load_config()
    conn       = init_db()
    interval_h = cfg.get("check_interval_hours", 4)

    accounts = cfg.get("accounts", {})
    if isinstance(accounts, list):
        total_accounts = len(accounts)
    else:
        total_accounts = sum(len(v) for v in accounts.values())

    log.info("TikTok 监控 v2 启动")
    log.info(f"监控账号: {total_accounts} 个")
    log.info(f"SEO关键词: {cfg.get('seo_keywords', [])}")
    log.info(f"下载目录: {cfg['download_dir']}")
    log.info(f"检查间隔: {interval_h} 小时")

    while True:
        run_date = datetime.now().strftime("%Y%m%d")
        cutoff   = int(time.time()) - 24 * 3600
        risks    = []

        log.info("=" * 55)
        log.info(f"开始本轮检查  [{run_date}]  仅下载24h内视频")

        run_accounts(cfg, conn, cutoff, run_date, risks)
        run_seo(cfg, conn, cutoff, run_date, risks)

        if risks:
            save_risk_report(risks, Path(cfg["download_dir"]), run_date)
            log.info(f"⚠️  本轮标记风险账号 {len(risks)} 个，请查看风险报告")

        log.info(f"本轮完成，等待 {interval_h} 小时...\n")
        time.sleep(interval_h * 3600)


if __name__ == "__main__":
    main()

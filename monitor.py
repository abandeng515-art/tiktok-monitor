#!/usr/bin/env python3
"""TikTok 对标账号监控 + 自动下载"""

import json
import sqlite3
import time
import logging
import re
from datetime import datetime
from pathlib import Path

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

CONFIG_PATH = Path(__file__).parent / "config.json"
DB_PATH = Path(__file__).parent / "downloaded.db"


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
            file_path     TEXT
        )
    """)
    conn.commit()
    return conn


def is_downloaded(conn: sqlite3.Connection, video_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM downloaded WHERE video_id = ?", (video_id,)
    ).fetchone() is not None


def mark_downloaded(conn, video_id, account, play_count, file_path):
    conn.execute(
        "INSERT OR IGNORE INTO downloaded VALUES (?,?,?,?,?)",
        (video_id, account, play_count, datetime.now().isoformat(), file_path),
    )
    conn.commit()


# ── 文件夹分级 ────────────────────────────────────────────────────────────────

def tier_folder(play_count: int, cfg: dict) -> str:
    high = cfg.get("tier_high", 1_000_000)
    mid  = cfg.get("tier_mid",  100_000)
    if play_count >= high:
        return f"爆款_{high // 10000}万+"
    if play_count >= mid:
        return f"潜力_{mid // 10000}万-{high // 10000}万"
    return f"普通_{mid // 10000}万以下"


# ── TikHub API ────────────────────────────────────────────────────────────────

class TikHubClient:
    BASE = "https://api.tikhub.io"

    def __init__(self, api_key: str):
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {api_key}"

    def get_user_videos(self, username: str, count: int = 30) -> list:
        url = f"{self.BASE}/api/v1/tiktok/app/v3/fetch_user_post_videos"
        params = {"unique_id": username.lstrip("@"), "count": count, "sort_type": 0}
        for attempt in range(3):
            try:
                r = self.s.get(url, params=params, timeout=30)
                r.raise_for_status()
                return r.json().get("data", {}).get("aweme_list", []) or []
            except Exception as e:
                if attempt < 2:
                    log.warning(f"  重试 {attempt+1}/3: {e}")
                    time.sleep(3)
                else:
                    log.error(f"  API error for {username}: {e}")
        return []

    @staticmethod
    def play_count(video: dict) -> int:
        stats = video.get("statistics") or {}
        for key in ("play_count", "playCount", "videoPlayCount"):
            v = stats.get(key)
            if v:
                return int(v)
        return int(video.get("play_count", 0) or 0)

    @staticmethod
    def download_url(video: dict) -> str:
        v = video.get("video") or {}
        # 优先从 bit_rate 列表里取 1080p
        for br in (v.get("bit_rate") or []):
            if "1080" in (br.get("gear_name") or ""):
                urls = (br.get("play_addr") or {}).get("url_list") or []
                if urls:
                    return urls[0]
        # 降级：取无水印 / 普通播放地址
        for field in ("download_no_watermark_addr", "download_addr", "play_addr"):
            obj = v.get(field) or {}
            urls = obj.get("url_list") or []
            if urls:
                return urls[0]
        return ""


# ── 下载 ──────────────────────────────────────────────────────────────────────

def safe_filename(text: str, max_len: int = 40) -> str:
    text = re.sub(r'[\\/:*?"<>|#%&{}]', "", text)
    return text.strip()[:max_len]


def download_video(url: str, path: Path) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://www.tiktok.com/",
        }
        r = requests.get(url, headers=headers, stream=True, timeout=120)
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
        log.error(f"  Download failed: {e}")
        if path.exists():
            path.unlink()
        return False


# ── 主流程 ────────────────────────────────────────────────────────────────────

def run_once(cfg: dict, conn: sqlite3.Connection, hours: int = 0):
    client = TikHubClient(cfg["api_key"])
    base_dir = Path(cfg["download_dir"])
    tiers_cfg = cfg.get("play_count_tiers", {})
    accounts = cfg["accounts"]
    cutoff = int(time.time()) - hours * 3600 if hours > 0 else 0

    log.info(f"开始检查 {len(accounts)} 个账号..." + (f"（仅下载最近 {hours}h）" if hours else ""))
    total_new = 0

    for account in accounts:
        log.info(f"▶ {account}")
        videos = client.get_user_videos(account, count=cfg.get("videos_per_check", 30))

        if not videos:
            log.warning(f"  没有获取到视频，跳过")
            time.sleep(2)
            continue

        new_count = 0
        for video in videos:
            vid_id = video.get("aweme_id", "")
            if not vid_id or is_downloaded(conn, vid_id):
                continue

            ts = video.get("create_time", 0)
            if cutoff and ts < cutoff:
                continue

            plays = TikHubClient.play_count(video)
            url   = TikHubClient.download_url(video)
            if not url:
                continue

            # 构建保存路径：日期 / 播放量分级 / 日期_账号_标题.mp4
            folder    = tier_folder(plays, tiers_cfg)
            acct_name = account.lstrip("@")
            run_date  = datetime.now().strftime("%Y%m%d")
            ts        = video.get("create_time", int(time.time()))
            date_str  = datetime.fromtimestamp(ts).strftime("%Y%m%d")
            desc      = safe_filename(video.get("desc", "") or "")
            fname     = f"{date_str}_{acct_name}" + (f"_{desc}" if desc else "") + f"_{vid_id}.mp4"
            save_path = base_dir / run_date / folder / fname

            plays_str = f"{plays:,}" if plays else "未知"
            log.info(f"  下载: {fname}  播放量={plays_str}")

            if download_video(url, save_path):
                mark_downloaded(conn, vid_id, account, plays, str(save_path))
                new_count += 1
                log.info(f"  ✓ 已保存")
            else:
                log.warning(f"  ✗ 下载失败，跳过")

            time.sleep(1)

        log.info(f"  共新增 {new_count} 个视频")
        total_new += new_count
        time.sleep(3)

    log.info(f"本轮完成，共下载 {total_new} 个新视频\n")


def main():
    cfg  = load_config()
    conn = init_db()

    interval_h = cfg.get("check_interval_hours", 4)
    log.info(f"TikTok 监控启动")
    log.info(f"监控账号: {len(cfg['accounts'])} 个")
    log.info(f"下载目录: {cfg['download_dir']}")
    log.info(f"检查间隔: {interval_h} 小时")

    while True:
        log.info("=" * 55)
        run_once(cfg, conn, hours=24)
        log.info(f"等待 {interval_h} 小时...")
        time.sleep(interval_h * 3600)


if __name__ == "__main__":
    main()

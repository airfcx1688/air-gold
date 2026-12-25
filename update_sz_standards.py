#!/usr/bin/env python3
"""
樊哥仲裁助理 · 深圳法定标准 VPS 自动更新脚本（零第三方依赖）
================================================================
用途：
  部署在 VPS 上配合 cron 定时运行（建议每天或每周执行一次），
  自动巡检深圳市人社局、深圳市统计局、国家统计局官网公告，
  发现新的最低工资标准或年度社平/人均可支配收入且通过合理性区间校验后，
  自动生成 .bak 备份并原子写入同目录下的 sz_standards.json，
  前端页面（樊哥仲裁助理.html）在打开时即自动联网同步最新标准与生效时间节点。

用法示例：
  1) 定时巡检官网并更新：
     python3 update_sz_standards.py --output /var/www/arb/sz_standards.json
  2) 仅试跑不写入（核对解析结果）：
     python3 update_sz_standards.py --output ./sz_standards.json --dry-run
  3) 如官网改版或发布扫描件PDF，管理员可一行命令直接推送新标准：
     python3 update_sz_standards.py --output ./sz_standards.json \
       --set-min-wage 2027-09-01,2850,26.8,"粤府函〔2027〕XX号（2027-09-01起）","https://hrss.sz.gov.cn/..."
     python3 update_sz_standards.py --output ./sz_standards.json \
       --set-avg-wage 2027,2026,204000,17000,152400,12700,59000

Crontab 示例（每天凌晨 03:30 自动检查更新）：
  30 3 * * * /usr/bin/python3 /var/www/arb/update_sz_standards.py --output /var/www/arb/sz_standards.json >> /var/log/sz_standards_sync.log 2>&1
"""

import argparse
import datetime
import json
import os
import re
import shutil
import ssl
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

OFFICIAL_FEEDS = {
    "sz_hrss_tzgg": "https://hrss.sz.gov.cn/tzgg/index.html",
    "sz_tjj_tjgb": "https://tjj.sz.gov.cn/zwgk/zfxxgkml/tjsj/tjgb/index.html",
    "nat_stats": "https://www.stats.gov.cn/sj/zxfb/index.html",
}


def fetch_html(url: str, timeout: int = 15) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
        try:
            return raw.decode(charset, errors="replace")
        except LookupError:
            return raw.decode("utf-8", errors="replace")


def extract_links(html: str, base_url: str, keywords: tuple[str, ...]) -> list[tuple[str, str]]:
    """提取包含关键字的官方通知链接 (abs_url, title)"""
    results = []
    seen = set()
    for m in re.finditer(r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html, re.I | re.S):
        href = m.group(1).strip()
        title = re.sub(r"<[^>]+>", "", m.group(2))
        title = re.sub(r"\s+", " ", title).strip()
        if not title:
            continue
        if all(k in title for k in keywords):
            abs_url = urllib.parse.urljoin(base_url, href)
            if abs_url not in seen and abs_url.startswith(("http://", "https://")):
                seen.add(abs_url)
                results.append((abs_url, title))
    return results


def strip_html(html: str) -> str:
    text = re.sub(r"<script\b[^>]*>.*?</script>", " ", html, flags=re.I | re.S)
    text = re.sub(r"<style\b[^>]*>.*?</style>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def parse_sz_min_wage_article(text: str, url: str) -> dict | None:
    """从深圳市人社局最低工资公告正文提取生效日期、月最低、小时最低与文号"""
    if "最低工资" not in text or "深圳" not in text:
        return None
    m_date = re.search(r"自?\s*(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*起", text)
    m_month = re.search(r"全日制[^。；\n]{0,30}?(\d{4}(?:\.\d+)?)\s*元/月", text)
    m_hour = re.search(r"非全日制[^。；\n]{0,30}?(\d{2}(?:\.\d+)?)\s*元/小时", text)
    if not (m_date and m_month and m_hour):
        return None
    year, month, day = int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3))
    try:
        eff_date = datetime.date(year, month, day).isoformat()
    except ValueError:
        return None
    monthly = round(float(m_month.group(1)), 2)
    hourly = round(float(m_hour.group(1)), 2)
    if not (2000 <= monthly <= 10000 and 15 <= hourly <= 200):
        return None
    m_doc = re.search(r"((?:粤府函|深人社规|深府函)〔20\d{2}〕\d+号)", text)
    doc_no = m_doc.group(1) if m_doc else "深圳市人社局公告"
    return {
        "from": eff_date,
        "monthly": int(monthly) if monthly.is_integer() else monthly,
        "hourly": hourly,
        "note": f"{doc_no}（{eff_date}起）",
        "url": url,
    }


def parse_sz_avg_wage_article(text: str, url: str) -> dict | None:
    """从深圳市统计局年度城镇非私营在岗职工平均工资公报提取统计年度与年/月社平"""
    if "城镇非私营单位" not in text or "在岗职工" not in text:
        return None
    m_yr = re.search(r"(20\d{2})\s*年\s*深圳市城镇非私营单位", text)
    m_ann = re.search(r"在岗职工年平均工资为?\s*([1-9]\d{4,6})\s*元", text)
    if not (m_yr and m_ann):
        return None
    stat_year = int(m_yr.group(1))
    sz_year = int(m_ann.group(1))
    if not (2025 <= stat_year <= 2099 and 150000 <= sz_year <= 600000):
        return None
    return {
        "year": stat_year + 1,
        "statYear": stat_year,
        "szYear": sz_year,
        "szMonth": round(sz_year / 12),
        "szUrl": url,
    }


def parse_nat_disp_article(text: str, url: str) -> dict | None:
    """从国家统计局居民收入发布提取上一年度城镇居民人均可支配收入"""
    if "城镇居民人均可支配收入" not in text:
        return None
    m_yr = re.search(r"(20\d{2})\s*年\s*居民收入", text)
    m_val = re.search(r"城镇居民人均可支配收入\s*([1-9]\d{4,5})\s*元", text)
    if not (m_yr and m_val):
        return None
    stat_year = int(m_yr.group(1))
    nat_disp = int(m_val.group(1))
    if not (2025 <= stat_year <= 2099 and 45000 <= nat_disp <= 250000):
        return None
    return {
        "year": stat_year + 1,
        "statYear": stat_year,
        "natDisp": nat_disp,
        "natUrl": url,
    }


def bump_bundle_version(data: dict, today: str) -> str:
    base = today.replace("-", ".")
    cur = str(data.get("bundleVersion", ""))
    if cur.startswith(base[:7]):
        parts = cur.split(".")
        try:
            seq = int(parts[-1]) + 1
            return f"{base[:7]}.{seq:02d}"
        except ValueError:
            pass
    return f"{base[:7]}.01"


def merge_min_wage(data: dict, item: dict) -> bool:
    arr = data.setdefault("minWage", [])
    existing = next((x for x in arr if x.get("from") == item["from"]), None)
    if existing:
        if (
            existing.get("monthly") == item["monthly"]
            and existing.get("hourly") == item["hourly"]
            and existing.get("note") == item["note"]
            and existing.get("url") == item["url"]
        ):
            return False
        existing.update(item)
    else:
        arr.append(item)
    arr.sort(key=lambda x: x["from"], reverse=True)
    return True


def merge_avg_wage(data: dict, patch: dict) -> bool:
    arr = data.setdefault("avgWageTable", [])
    yr = int(patch["year"])
    existing = next((x for x in arr if int(x.get("year", 0)) == yr), None)
    if existing:
        changed = False
        for k, v in patch.items():
            if v not in (None, "") and existing.get(k) != v:
                existing[k] = v
                changed = True
        return changed
    # 若新年度仅公布部分指标（例如国统局1月先发，深社平6月发），其余字段沿用上一年度兜底直至公布
    prev = arr[0] if arr else {}
    new_row = {
        "year": yr,
        "statYear": int(patch.get("statYear", yr - 1)),
        "szYear": int(patch.get("szYear", prev.get("szYear", 193881))),
        "szMonth": int(patch.get("szMonth", prev.get("szMonth", 16157))),
        "gdYear": int(patch.get("gdYear", prev.get("gdYear", 145651))),
        "gdMonth": int(patch.get("gdMonth", prev.get("gdMonth", 12138))),
        "natDisp": int(patch.get("natDisp", prev.get("natDisp", 56502))),
        "szUrl": patch.get("szUrl", ""),
        "gdUrl": patch.get("gdUrl", ""),
        "natUrl": patch.get("natUrl", ""),
    }
    arr.append(new_row)
    arr.sort(key=lambda x: int(x["year"]), reverse=True)
    return True


def atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
    fd, tmp_name = tempfile.mkstemp(prefix=".sz_std_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description="樊哥仲裁助理 · 深圳法定标准 VPS 自动更新器")
    parser.add_argument("--output", default="sz_standards.json", help="目标 sz_standards.json 路径")
    parser.add_argument("--timeout", type=int, default=15, help="单次 HTTP 请求超时秒数（默认15）")
    parser.add_argument("--dry-run", action="store_true", help="试跑模式：仅打印检测结果，不写入文件")
    parser.add_argument("--skip-web", action="store_true", help="跳过官网抓取（配合 --set-* 手动推送使用）")
    parser.add_argument(
        "--set-min-wage",
        help="手动写入最低工资：YYYY-MM-DD,月最低,小时最低,文号备注[,官方URL]",
    )
    parser.add_argument(
        "--set-avg-wage",
        help="手动写入年度社平：适用年,统计年,深年社平,深月社平,粤年社平,粤月社平,全国城镇人均可支配",
    )
    args = parser.parse_args()

    out_path = Path(args.output).resolve()
    if not out_path.exists():
        print(f"[ERROR] 未找到基准清单文件：{out_path}", file=sys.stderr)
        return 2

    data = json.loads(out_path.read_text(encoding="utf-8"))
    today = datetime.date.today().isoformat()
    changed = False

    # 1. 处理管理员手动推送参数
    if args.set_min_wage:
        parts = [p.strip() for p in args.set_min_wage.split(",")]
        if len(parts) < 4:
            print("[ERROR] --set-min-wage 格式应为: YYYY-MM-DD,月最低,小时最低,文号备注[,官方URL]", file=sys.stderr)
            return 2
        item = {
            "from": parts[0],
            "monthly": round(float(parts[1]), 2),
            "hourly": round(float(parts[2]), 2),
            "note": parts[3],
            "url": parts[4] if len(parts) >= 5 else "",
        }
        if merge_min_wage(data, item):
            changed = True
            print(f"[MANUAL] 已更新最低工资节点：{item['from']} -> {item['monthly']}元/月")

    if args.set_avg_wage:
        parts = [p.strip() for p in args.set_avg_wage.split(",")]
        if len(parts) < 7:
            print("[ERROR] --set-avg-wage 格式应为: 适用年,统计年,深年社平,深月社平,粤年社平,粤月社平,全国城镇人均可支配", file=sys.stderr)
            return 2
        patch = {
            "year": int(parts[0]),
            "statYear": int(parts[1]),
            "szYear": int(parts[2]),
            "szMonth": int(parts[3]),
            "gdYear": int(parts[4]),
            "gdMonth": int(parts[5]),
            "natDisp": int(parts[6]),
        }
        if merge_avg_wage(data, patch):
            changed = True
            print(f"[MANUAL] 已更新 {patch['year']} 年度社平档位：深月社平 {patch['szMonth']}元")

    # 2. 官网巡检抓取
    if not args.skip_web:
        # 2.1 深圳人社局最低工资公告
        try:
            idx_html = fetch_html(OFFICIAL_FEEDS["sz_hrss_tzgg"], timeout=args.timeout)
            links = extract_links(idx_html, OFFICIAL_FEEDS["sz_hrss_tzgg"], ("最低工资",))
            for url, title in links[:3]:
                art_text = strip_html(fetch_html(url, timeout=args.timeout))
                parsed = parse_sz_min_wage_article(art_text, url)
                if parsed and merge_min_wage(data, parsed):
                    changed = True
                    print(f"[WEB] 发现深圳新最低工资标准：{parsed['from']} -> {parsed['monthly']}元/月 ({title})")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            print(f"[WARN] 巡检深圳人社局跳过：{exc}")

        # 2.2 深圳市统计局社平公报
        try:
            idx_html = fetch_html(OFFICIAL_FEEDS["sz_tjj_tjgb"], timeout=args.timeout)
            links = extract_links(idx_html, OFFICIAL_FEEDS["sz_tjj_tjgb"], ("平均工资",))
            for url, title in links[:3]:
                art_text = strip_html(fetch_html(url, timeout=args.timeout))
                parsed = parse_sz_avg_wage_article(art_text, url)
                if parsed and merge_avg_wage(data, parsed):
                    changed = True
                    print(f"[WEB] 发现深圳新年度社平：{parsed['year']}年 -> 月社平 {parsed['szMonth']}元 ({title})")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            print(f"[WARN] 巡检深圳市统计局跳过：{exc}")

        # 2.3 国家统计局居民收入公报（一次性工亡补助金基数）
        try:
            idx_html = fetch_html(OFFICIAL_FEEDS["nat_stats"], timeout=args.timeout)
            links = extract_links(idx_html, OFFICIAL_FEEDS["nat_stats"], ("居民收入",))
            for url, title in links[:3]:
                art_text = strip_html(fetch_html(url, timeout=args.timeout))
                parsed = parse_nat_disp_article(art_text, url)
                if parsed and merge_avg_wage(data, parsed):
                    changed = True
                    print(f"[WEB] 发现全国新城镇人均可支配收入：{parsed['year']}年 -> {parsed['natDisp']}元 ({title})")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            print(f"[WARN] 巡检国家统计局跳过：{exc}")

    if changed:
        data["bundleVersion"] = bump_bundle_version(data, today)
        data["updatedAt"] = today
        data["sourceLabel"] = f"深圳权威标准库（VPS在线同步 · {today}）"
        if args.dry_run:
            print(f"[DRY-RUN] 检测到标准变更，拟升级至 v{data['bundleVersion']}（未写入磁盘）")
        else:
            atomic_write_json(out_path, data)
            print(f"[OK] 已原子更新 {out_path} -> v{data['bundleVersion']}（已自动备份 .bak）")
    else:
        print(f"[OK] {today} 巡检完成：当前 v{data.get('bundleVersion')} 已是最新，无需变更。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
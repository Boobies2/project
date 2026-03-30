from __future__ import annotations

import argparse
import json
import time
from datetime import datetime
from pathlib import Path

from egrul_parser import (
    find_existing_pdf,
    get_chrome,
    parse_one_inn,
    save_report,
    ts,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="EGRUL parser by INN list from JSON.")
    parser.add_argument("--inn-json", default="data/inn_part_1.json", help="Path to JSON file with INN list.")
    parser.add_argument("--download-dir", default="data/egrul", help="Directory for downloaded excerpts.")
    parser.add_argument("--timeout", type=int, default=20, help="Timeout per INN in seconds.")
    parser.add_argument("--delay", type=float, default=40.0, help="Delay between INN requests (seconds).")
    parser.add_argument("--limit", type=int, default=0, help="Limit number of INNs (0 means all).")
    parser.add_argument("--show-browser", action="store_true", help="Show Chrome window.")
    parser.add_argument("--headless", action="store_true", help="Force headless mode.")
    parser.add_argument("--retries", type=int, default=2, help="Retries per INN on error.")
    parser.add_argument("--debug-dir", default="data/egrul/debug", help="Debug dumps for failed INN.")
    parser.add_argument("--force", action="store_true", help="Force parsing even if INN PDF already exists.")
    return parser.parse_args()


def read_inns_from_json(path: Path, limit: int = 0) -> list[str]:
    if not path.exists():
        raise FileNotFoundError(f"INN JSON not found: {path}")

    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("INN JSON must be a list.")

    inns = []
    seen = set()
    for item in data:
        inn = str(item or "").strip()
        if not inn or inn in seen:
            continue
        seen.add(inn)
        inns.append(inn)

    if limit > 0:
        return inns[:limit]
    return inns


def main() -> None:
    args = parse_args()
    inn_json = Path(args.inn_json)
    download_dir = Path(args.download_dir)
    debug_dir = Path(args.debug_dir)
    download_dir.mkdir(parents=True, exist_ok=True)

    inns = read_inns_from_json(inn_json, limit=args.limit)
    if not inns:
        print("No INN values found in JSON.")
        return

    print(f"Total INN to process: {len(inns)}")
    report_rows: list[dict[str, str]] = []

    driver = None
    try:
        for idx, inn in enumerate(inns, start=1):
            print(f"[{idx}/{len(inns)}] INN={inn}")
            row = {
                "inn": inn,
                "status": "failed",
                "file": "",
                "error": "",
                "processed_at": datetime.now().isoformat(timespec="seconds"),
            }

            if not args.force:
                existing = find_existing_pdf(download_dir, inn)
                if existing is not None:
                    row["status"] = "skipped"
                    row["file"] = str(existing)
                    print(f"  Skipped: existing PDF found ({existing.name})")
                    report_rows.append(row)
                    continue

            if driver is None:
                driver = get_chrome(download_dir, show_browser=args.show_browser, headless=args.headless)

            for attempt in range(1, max(args.retries, 1) + 1):
                try:
                    file_path = parse_one_inn(
                        driver=driver,
                        inn=inn,
                        download_dir=download_dir,
                        timeout=args.timeout,
                        debug_dir=debug_dir,
                    )
                    row["status"] = "ok"
                    row["file"] = str(file_path)
                    print(f"  Downloaded: {file_path.name}")
                    break
                except Exception as exc:
                    row["error"] = f"{type(exc).__name__}: {exc}"
                    print(f"  Attempt {attempt} failed: {row['error']}")
                    if attempt < max(args.retries, 1):
                        time.sleep(max(args.delay, 0.0))

            if row["status"] != "ok":
                print("  ERROR: failed after retries.")
            report_rows.append(row)
            time.sleep(max(args.delay, 0.0))
    finally:
        if driver is not None:
            driver.quit()

    report_path = download_dir / f"egrul_report_from_json_{ts()}.csv"
    latest_path = download_dir / "egrul_report_from_json_latest.csv"
    save_report(report_rows, report_path)
    save_report(report_rows, latest_path)

    ok_cnt = sum(1 for r in report_rows if r["status"] == "ok")
    skipped_cnt = sum(1 for r in report_rows if r["status"] == "skipped")
    failed_cnt = sum(1 for r in report_rows if r["status"] == "failed")
    print(f"Done. Success: {ok_cnt}, skipped: {skipped_cnt}, failed: {failed_cnt}")
    print(f"Report: {report_path}")


if __name__ == "__main__":
    main()


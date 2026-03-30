from __future__ import annotations

import argparse
import re
import time
from datetime import datetime
from pathlib import Path

from db_schema import DB_PATH, get_conn
from egrul_parser import find_existing_pdf, get_chrome, parse_one_inn, save_report, ts

INN_RE = re.compile(r"^\d{10,12}$")
INN_FROM_FILENAME_RE = re.compile(r"^(\d{10,12})_")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download missing EGRUL PDF files for INN from companies table."
    )
    parser.add_argument("--db", default=str(DB_PATH), help="Path to SQLite DB.")
    parser.add_argument("--download-dir", default="data/egrul", help="Directory for downloaded excerpts.")
    parser.add_argument("--timeout", type=int, default=20, help="Timeout per INN in seconds.")
    parser.add_argument("--delay", type=float, default=40.0, help="Delay between INN requests (seconds).")
    parser.add_argument("--limit", type=int, default=0, help="Limit number of INN (0 means all missing).")
    parser.add_argument("--show-browser", action="store_true", help="Show Chrome window.")
    parser.add_argument("--headless", action="store_true", help="Force headless mode.")
    parser.add_argument("--retries", type=int, default=2, help="Retries per INN on error.")
    parser.add_argument("--debug-dir", default="data/egrul/debug", help="Debug dumps for failed INN.")
    parser.add_argument("--force", action="store_true", help="Ignore existing files and re-download.")
    return parser.parse_args()


def get_company_inns(db_path: Path) -> list[str]:
    conn = get_conn(db_path)
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT TRIM(inn) AS inn
            FROM companies
            WHERE inn IS NOT NULL AND TRIM(inn) <> ''
            ORDER BY inn
            """
        ).fetchall()
    finally:
        conn.close()
    inns = [str(r["inn"]).strip() for r in rows]
    return [inn for inn in inns if INN_RE.match(inn)]


def get_existing_pdf_inns(download_dir: Path) -> set[str]:
    inns: set[str] = set()
    for p in download_dir.glob("*.pdf"):
        m = INN_FROM_FILENAME_RE.match(p.name)
        if m:
            inns.add(m.group(1))
    return inns


def get_missing_inns(all_inns: list[str], download_dir: Path) -> list[str]:
    existing_inns = get_existing_pdf_inns(download_dir)
    return [inn for inn in all_inns if inn not in existing_inns]


def run_sync_missing(
    db_path: Path = DB_PATH,
    download_dir: Path = Path("data/egrul"),
    timeout: int = 20,
    delay: float = 40.0,
    limit: int = 0,
    show_browser: bool = False,
    headless: bool = False,
    retries: int = 2,
    debug_dir: Path = Path("data/egrul/debug"),
    force: bool = False,
) -> dict[str, object]:
    download_dir.mkdir(parents=True, exist_ok=True)

    all_inns = get_company_inns(db_path)
    if not all_inns:
        print("No INN values found in companies table.")
        return {
            "total_inns": 0,
            "to_process": 0,
            "downloaded": 0,
            "skipped": 0,
            "failed": 0,
            "report_path": "",
            "latest_report_path": "",
        }

    if force:
        target_inns = all_inns
    else:
        target_inns = get_missing_inns(all_inns, download_dir)

    if limit > 0:
        target_inns = target_inns[:limit]

    print(f"Total INN in companies: {len(all_inns)}")
    print(f"INN to process: {len(target_inns)} (force={force})")
    if not target_inns:
        print("No missing INN. Nothing to download.")
        return {
            "total_inns": len(all_inns),
            "to_process": 0,
            "downloaded": 0,
            "skipped": 0,
            "failed": 0,
            "report_path": "",
            "latest_report_path": "",
        }

    report_rows: list[dict[str, str]] = []
    driver = None
    try:
        for idx, inn in enumerate(target_inns, start=1):
            print(f"[{idx}/{len(target_inns)}] INN={inn}")
            row = {
                "inn": inn,
                "status": "failed",
                "file": "",
                "error": "",
                "processed_at": datetime.now().isoformat(timespec="seconds"),
            }

            if not force:
                existing = find_existing_pdf(download_dir, inn)
                if existing is not None:
                    row["status"] = "skipped"
                    row["file"] = str(existing)
                    print(f"  Skipped: existing PDF found ({existing.name})")
                    report_rows.append(row)
                    continue

            if driver is None:
                driver = get_chrome(download_dir, show_browser=show_browser, headless=headless)

            for attempt in range(1, max(retries, 1) + 1):
                try:
                    file_path = parse_one_inn(
                        driver=driver,
                        inn=inn,
                        download_dir=download_dir,
                        timeout=timeout,
                        debug_dir=debug_dir,
                    )
                    row["status"] = "ok"
                    row["file"] = str(file_path)
                    print(f"  Downloaded: {file_path.name}")
                    break
                except Exception as exc:
                    row["error"] = f"{type(exc).__name__}: {exc}"
                    print(f"  Attempt {attempt} failed: {row['error']}")
                    if attempt < max(retries, 1):
                        time.sleep(max(delay, 0.0))

            if row["status"] != "ok":
                print("  ERROR: failed after retries.")

            report_rows.append(row)
            time.sleep(max(delay, 0.0))
    finally:
        if driver is not None:
            driver.quit()

    report_path = download_dir / f"egrul_report_missing_{ts()}.csv"
    latest_path = download_dir / "egrul_report_missing_latest.csv"
    save_report(report_rows, report_path)
    save_report(report_rows, latest_path)

    ok_cnt = sum(1 for r in report_rows if r["status"] == "ok")
    skipped_cnt = sum(1 for r in report_rows if r["status"] == "skipped")
    failed_cnt = sum(1 for r in report_rows if r["status"] == "failed")
    print(f"Done. Success: {ok_cnt}, skipped: {skipped_cnt}, failed: {failed_cnt}")
    print(f"Report: {report_path}")
    return {
        "total_inns": len(all_inns),
        "to_process": len(target_inns),
        "downloaded": ok_cnt,
        "skipped": skipped_cnt,
        "failed": failed_cnt,
        "report_path": str(report_path),
        "latest_report_path": str(latest_path),
    }


def main() -> None:
    args = parse_args()
    run_sync_missing(
        db_path=Path(args.db),
        download_dir=Path(args.download_dir),
        timeout=args.timeout,
        delay=args.delay,
        limit=args.limit,
        show_browser=args.show_browser,
        headless=args.headless,
        retries=args.retries,
        debug_dir=Path(args.debug_dir),
        force=args.force,
    )


if __name__ == "__main__":
    main()

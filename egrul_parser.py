"""Download EGRUL excerpts for active organizations from SQLite.

Flow:
1) Read INN values from organizations with active status.
2) Open https://egrul.nalog.ru/index.html
3) Fill search field and click "Найти"
4) Click first "Получить выписку"
5) Wait download and save file into data/egrul
"""

from __future__ import annotations

import argparse
import csv
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait


INDEX_URL = "https://egrul.nalog.ru/index.html"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="EGRUL parser for active organizations by INN.")
    parser.add_argument("--db", default="data/companies.db", help="Path to SQLite DB.")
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


def ts() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def get_active_inns(db_path: Path, limit: int = 0) -> list[str]:
    if not db_path.exists():
        raise FileNotFoundError(f"DB file not found: {db_path}")

    sql = """
    SELECT DISTINCT inn
    FROM organizations
    WHERE inn IS NOT NULL
      AND TRIM(inn) <> ''
      AND status_name IS NOT NULL
      AND (
          LOWER(status_name) LIKE 'действующ%'
          OR status_name LIKE 'Действующая%'
      )
    ORDER BY organization_id
    """
    params: tuple[object, ...] = ()
    if limit > 0:
        sql += " LIMIT ?"
        params = (limit,)

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [str(row[0]).strip() for row in rows if str(row[0]).strip()]


def get_chrome(download_dir: Path, show_browser: bool, headless: bool) -> webdriver.Chrome:
    options = Options()
    if headless or not show_browser:
        options.add_argument("--headless=new")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1920,1080")
    options.add_experimental_option(
        "prefs",
        {
            "download.default_directory": str(download_dir.resolve()),
            "download.prompt_for_download": False,
            "download.directory_upgrade": True,
            "safebrowsing.enabled": True,
        },
    )
    return webdriver.Chrome(options=options)


def wait_download(download_dir: Path, before: set[Path], timeout: int) -> Path:
    deadline = time.time() + timeout
    while time.time() < deadline:
        files = {p for p in download_dir.iterdir() if p.is_file()}
        new_files = files - before
        if new_files:
            temp = [p for p in new_files if p.suffix.lower() in {".crdownload", ".part", ".tmp"}]
            if not temp:
                return max(new_files, key=lambda p: p.stat().st_mtime)
        time.sleep(0.5)
    raise TimeoutException("Download not completed before timeout.")


def unique_target(base_dir: Path, inn: str, suffix: str) -> Path:
    candidate = base_dir / f"{inn}_{ts()}{suffix}"
    i = 1
    while candidate.exists():
        candidate = base_dir / f"{inn}_{ts()}_{i}{suffix}"
        i += 1
    return candidate


def find_existing_pdf(download_dir: Path, inn: str) -> Path | None:
    candidates = sorted(
        [
            p
            for p in download_dir.glob(f"{inn}_*")
            if p.is_file() and p.suffix.lower() == ".pdf"
        ],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def click_with_fallback(driver: webdriver.Chrome, element) -> None:
    try:
        element.click()
    except Exception:
        driver.execute_script("arguments[0].click();", element)


def find_excerpt_button(driver: webdriver.Chrome, timeout: int):
    wait = WebDriverWait(driver, timeout)
    # Priority selectors provided from browser devtools.
    primary_selectors = [
        (By.CSS_SELECTOR, "#resultContent > div > div.res-line > button"),
        (By.XPATH, "//*[@id='resultContent']/div/div[3]/button"),
    ]

    for by, selector in primary_selectors:
        try:
            wait.until(EC.presence_of_element_located((by, selector)))
            elements = driver.find_elements(by, selector)
            for el in elements:
                try:
                    if el.is_displayed() and el.is_enabled():
                        return el
                except Exception:
                    continue
            if elements:
                return elements[0]
        except Exception:
            continue

    # Fallback: generic class selector.
    wait.until(EC.presence_of_all_elements_located((By.CSS_SELECTOR, ".btn-with-icon.btn-excerpt.op-excerpt")))
    candidates = driver.find_elements(By.CSS_SELECTOR, ".btn-with-icon.btn-excerpt.op-excerpt")
    for el in candidates:
        try:
            if el.is_displayed() and el.is_enabled():
                return el
        except Exception:
            continue
    if candidates:
        return candidates[0]
    raise TimeoutException("Excerpt button with class 'btn-with-icon btn-excerpt op-excerpt' not found.")


def dump_debug(driver: webdriver.Chrome, debug_dir: Path, inn: str, reason: str) -> tuple[Path, Path]:
    debug_dir.mkdir(parents=True, exist_ok=True)
    stamp = ts()
    safe_reason = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in reason)[:40]
    html_path = debug_dir / f"{inn}_{safe_reason}_{stamp}.html"
    png_path = debug_dir / f"{inn}_{safe_reason}_{stamp}.png"
    try:
        html_path.write_text(driver.page_source, encoding="utf-8")
    except Exception:
        html_path.write_text("<failed to save page source>", encoding="utf-8")
    try:
        driver.save_screenshot(str(png_path))
    except Exception:
        png_path.write_text("failed to save screenshot", encoding="utf-8")
    return html_path, png_path


def wait_until_any(wait: WebDriverWait, checks: list[Callable[[webdriver.Chrome], bool]]) -> bool:
    def _predicate(driver: webdriver.Chrome) -> bool:
        for fn in checks:
            try:
                if fn(driver):
                    return True
            except Exception:
                continue
        return False

    return bool(wait.until(_predicate))


def parse_one_inn(
    driver: webdriver.Chrome,
    inn: str,
    download_dir: Path,
    timeout: int,
    debug_dir: Path,
) -> Path:
    wait = WebDriverWait(driver, timeout)
    before = {p for p in download_dir.iterdir() if p.is_file()}

    driver.get(INDEX_URL)
    query_input = wait.until(EC.element_to_be_clickable((By.ID, "query")))
    query_input.click()
    query_input.send_keys(Keys.CONTROL, "a")
    query_input.send_keys(Keys.DELETE)
    query_input.send_keys(inn)

    try:
        search_btn = wait.until(EC.element_to_be_clickable((By.ID, "btnSearch")))
        click_with_fallback(driver, search_btn)
    except Exception:
        query_input.send_keys(Keys.ENTER)

    try:
        wait_until_any(
            wait,
            [
                lambda d: len(d.find_elements(By.CSS_SELECTOR, "#resultContent .btn-with-icon.btn-excerpt.op-excerpt")) > 0,
                lambda d: "По заданным критериям поиска совпадений не найдено"
                in d.page_source,
                lambda d: "Введите символы с картинки" in d.page_source,
            ],
        )
    except TimeoutException as exc:
        html_path, png_path = dump_debug(driver, debug_dir, inn, "search_timeout")
        raise RuntimeError(
            f"Timeout waiting search results; debug: {html_path.name}, {png_path.name}"
        ) from exc

    page_source = driver.page_source
    if "По заданным критериям поиска совпадений не найдено" in page_source:
        raise RuntimeError("No results for this INN.")
    if "Введите символы с картинки" in page_source:
        html_path, png_path = dump_debug(driver, debug_dir, inn, "captcha")
        raise RuntimeError(f"Captcha is required; debug: {html_path.name}, {png_path.name}")

    excerpt_btn = find_excerpt_button(driver, timeout)
    click_with_fallback(driver, excerpt_btn)

    downloaded = wait_download(download_dir, before, timeout)
    target = unique_target(download_dir, inn, downloaded.suffix or ".bin")
    downloaded.replace(target)
    return target


def save_report(rows: list[dict[str, str]], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    headers = ["inn", "status", "file", "error", "processed_at"]
    with output_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=headers)
        writer.writeheader()
        writer.writerows(rows)


def main() -> None:
    args = parse_args()
    db_path = Path(args.db)
    download_dir = Path(args.download_dir)
    download_dir.mkdir(parents=True, exist_ok=True)
    debug_dir = Path(args.debug_dir)

    inns = get_active_inns(db_path, limit=args.limit)
    if not inns:
        print("No active INN values found in DB.")
        return

    print(f"Total INN to process: {len(inns)}")
    report_rows: list[dict[str, str]] = []

    driver: webdriver.Chrome | None = None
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

    report_path = download_dir / f"egrul_report_{ts()}.csv"
    latest_path = download_dir / "egrul_report_latest.csv"
    save_report(report_rows, report_path)
    save_report(report_rows, latest_path)
    ok_cnt = sum(1 for r in report_rows if r["status"] == "ok")
    skipped_cnt = sum(1 for r in report_rows if r["status"] == "skipped")
    failed_cnt = sum(1 for r in report_rows if r["status"] == "failed")
    print(f"Done. Success: {ok_cnt}, skipped: {skipped_cnt}, failed: {failed_cnt}")
    print(f"Report: {report_path}")


if __name__ == "__main__":
    main()

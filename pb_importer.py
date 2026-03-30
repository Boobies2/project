"""
pb_importer.py
Скачивает xlsx из «Прозрачного бизнеса» и импортирует компании в БД.
"""

from __future__ import annotations

import os
import random
import re
import sqlite3
import time
import traceback
from datetime import datetime
from pathlib import Path

try:
    import openpyxl
except ImportError:
    print("Установите openpyxl: pip install openpyxl")
    raise

from db_schema import DB_PATH, get_conn, init_db

DOWNLOAD_DIR = Path("data")
XLSX_FILE = DOWNLOAD_DIR / "data.xlsx"

PB_WARMUP_URL = (
    "https://pb.nalog.ru/search-ext.html#t=1773985990563&mode=search-ul-ext&page=1&pageSize=10"
    "&regionUlExt=25&cityUlExt=2500000200000&arrearUlExt=0%3B10000001&sschrUlExt=0%3B10001"
    "&taxpayUlExt=0%3B10000001&expenseUlExt=0%3B10000001&revenueUlExt=0%3B10000001"
    "&ausnUlExt=1&eshnUlExt=1&sprUlExt=1&usnUlExt=1"
)

PB_DOWNLOAD_URL = (
    "https://pb.nalog.ru/search-ext.html#t=1774834247973&mode=search-ul-ext&page=1&pageSize=10&regionUlExt=25&cityUlExt=2500000100000&statusUlExt=10&arrearUlExt=0%3B10000001&sschrUlExt=0%3B10001&taxpayUlExt=0%3B10000001&expenseUlExt=0%3B10000001&revenueUlExt=0%3B10000001&ausnUlExt=1&eshnUlExt=1&sprUlExt=1&usnUlExt=1"
)


def download_pb_xlsx(download_dir: Path = DOWNLOAD_DIR) -> Path | None:
    """Скачивает xlsx через Selenium."""
    try:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.chrome.service import Service
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.webdriver.support.ui import WebDriverWait
        from webdriver_manager.chrome import ChromeDriverManager
    except ImportError:
        print("Установите selenium и webdriver-manager")
        return None

    download_dir.mkdir(parents=True, exist_ok=True)
    abs_dir = str(download_dir.resolve())

    prefs = {
        "download.default_directory": abs_dir,
        "download.prompt_for_download": False,
        "download.directory_upgrade": True,
        "safebrowsing.enabled": True,
    }

    options = Options()
    options.add_experimental_option("prefs", prefs)
    # На сервере без GUI обычно нужен headless-режим.
    if os.getenv("PB_HEADLESS", "1") == "1":
        options.add_argument("--headless=new")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--window-size=1920,1080")

    chrome_binary = os.getenv("CHROME_BINARY", "").strip()
    if chrome_binary:
        options.binary_location = chrome_binary

    driver = None
    chromedriver_env = os.getenv("CHROMEDRIVER", "").strip()
    driver_errors: list[str] = []

    if chromedriver_env:
        try:
            driver = webdriver.Chrome(service=Service(chromedriver_env), options=options)
        except Exception as exc:
            driver_errors.append(f"CHROMEDRIVER={chromedriver_env}: {exc}")

    if driver is None:
        for local_driver in ("/usr/bin/chromedriver", "/usr/local/bin/chromedriver"):
            if not Path(local_driver).exists():
                continue
            try:
                driver = webdriver.Chrome(service=Service(local_driver), options=options)
                break
            except Exception as exc:
                driver_errors.append(f"{local_driver}: {exc}")

    if driver is None:
        try:
            driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=options)
        except Exception as exc:
            driver_errors.append(f"webdriver-manager: {exc}")
            print("Не удалось запустить Chrome WebDriver.")
            print("Проверьте установку браузера/драйвера и переменные:")
            print("  CHROME_BINARY=/usr/bin/google-chrome (или chromium)")
            print("  CHROMEDRIVER=/usr/bin/chromedriver")
            for err in driver_errors:
                print(f"  - {err}")
            return None

    wait = WebDriverWait(driver, 30)

    def human_delay() -> None:
        time.sleep(random.uniform(2, 4))

    def wait_for_download(directory: str, started_at: float, timeout: int = 180) -> Path | None:
        end_time = time.time() + timeout
        while time.time() < end_time:
            candidates = []
            for p in Path(directory).glob("*.xlsx"):
                try:
                    if p.stat().st_mtime >= started_at:
                        candidates.append(p)
                except OSError:
                    continue
            if candidates:
                # Берем самый свежий файл, если скачалось несколько.
                return max(candidates, key=lambda p: p.stat().st_mtime)
            time.sleep(0.5)
        return None

    downloaded_file: Path | None = None

    try:
        # Для headless Chrome разрешаем загрузки через CDP.
        try:
            driver.execute_cdp_cmd(
                "Page.setDownloadBehavior",
                {"behavior": "allow", "downloadPath": abs_dir},
            )
        except Exception:
            pass

        # Сначала открываем «прогревочный» URL, затем скачиваем только с целевого.
        driver.get(PB_WARMUP_URL)
        human_delay()
        driver.get(PB_DOWNLOAD_URL)
        human_delay()

        btn = wait.until(EC.presence_of_element_located((By.ID, "downloadSearchResultLnk")))
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", btn)
        human_delay()
        started_at = time.time()
        driver.execute_script("arguments[0].click();", btn)

        result = wait_for_download(abs_dir, started_at=started_at)
        if result:
            print(f"Скачан файл: {result}")
            target = download_dir / f"pb_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
            result.rename(target)
            downloaded_file = target
        else:
            print(f"Файл не скачался за 180 секунд с URL: {PB_DOWNLOAD_URL[:60]}...")
    except Exception as exc:
        print(f"Ошибка при скачивании с {PB_DOWNLOAD_URL[:60]}: {exc}")
        traceback.print_exc()
    finally:
        driver.quit()

    return downloaded_file


def parse_xlsx_companies(xlsx_path: Path) -> list[dict]:
    """
    Читает xlsx и возвращает список компаний.
    В выгрузке первые 4 строки служебные, поэтому начинаем с 5-й.
    """
    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    ws = wb.active
    # В выгрузке ПБ часто неверная dimension (A1), из-за чего openpyxl читает только 1 строку.
    if ws.max_row == 1 and ws.max_column == 1 and hasattr(ws, "reset_dimensions"):
        ws.reset_dimensions()

    companies: list[dict] = []
    header_idx: dict[str, int] = {}

    header_keywords = ["инн", "наименование", "статус"]

    for row_num, row in enumerate(ws.iter_rows(values_only=True), start=1):
        if row_num <= 4:
            continue

        row_str = [str(cell).strip() if cell is not None else "" for cell in row]
        if not any(row_str):
            continue

        if not header_idx:
            row_lower = [cell.lower() for cell in row_str]
            hits = sum(1 for kw in header_keywords if any(kw in cell for cell in row_lower))
            if hits >= 2:
                header_idx = {value.lower(): i for i, value in enumerate(row_str) if value}
                print(f"Заголовок найден в строке {row_num}: {row_str[:6]}")
            continue

        def get_col(*keys: str) -> str:
            for key in keys:
                key_l = key.lower()
                for header_name, idx in header_idx.items():
                    if key_l in header_name:
                        return row_str[idx] if idx < len(row_str) else ""
            return ""

        inn = get_col("инн организации", "инн").replace(" ", "")
        name = get_col("наименование организации", "наименование")

        if not inn or not name:
            continue
        if not re.match(r"^\d{10,12}$", inn):
            continue

        okved_raw = get_col("оквэд")
        okved_parts = okved_raw.split(" - ", 1)
        okved_code = okved_parts[0].strip()
        okved_name = okved_parts[1].strip() if len(okved_parts) > 1 else ""
        status_raw = get_col("статус организации", "статус").lower()

        companies.append(
            {
                "inn": inn,
                "name": name.strip(),
                "region": get_col("регион нахождения", "регион").strip(),
                "okved": okved_code,
                "okved_name": okved_name,
                "status": "active" if "действующая" in status_raw else "other",
            }
        )

    wb.close()
    print(f"Итого компаний: {len(companies)}")
    return companies


def import_companies_to_db(
    companies: list[dict],
    conn: sqlite3.Connection,
    source_file: str,
    replace_snapshot: bool = True,
) -> tuple[int, int]:
    """
    Импортирует компании в БД.
    - Всегда делает upsert по inn (новые значения заменяют старые).
    - В режиме replace_snapshot удаляет записи, которых нет в текущей выгрузке.
    """
    now = datetime.now().isoformat()
    upserted = 0

    for company in companies:
        try:
            conn.execute(
                """
                INSERT INTO companies (inn, name, region, okved, okved_name, status, added_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(inn) DO UPDATE SET
                    name=excluded.name,
                    region=excluded.region,
                    okved=excluded.okved,
                    okved_name=excluded.okved_name,
                    status=excluded.status,
                    updated_at=excluded.updated_at
                """,
                (
                    company["inn"],
                    company["name"],
                    company["region"],
                    company["okved"],
                    company["okved_name"],
                    company["status"],
                    now,
                    now,
                ),
            )
            upserted += 1
        except Exception as exc:
            print(f"Ошибка для ИНН {company.get('inn')}: {exc}")

    # Сохраняем сырые данные только для текущего файла, чтобы не плодить дубли.
    conn.execute("DELETE FROM pb_raw WHERE source_file = ?", (source_file,))
    conn.executemany(
        "INSERT INTO pb_raw (inn, raw_data, source_file, imported_at) VALUES (?,?,?,?)",
        [(company["inn"], str(company), source_file, now) for company in companies],
    )

    deleted = 0
    if replace_snapshot and companies:
        conn.execute("DROP TABLE IF EXISTS _pb_snapshot_inn")
        conn.execute("CREATE TEMP TABLE _pb_snapshot_inn (inn TEXT PRIMARY KEY)")
        conn.executemany(
            "INSERT OR IGNORE INTO _pb_snapshot_inn (inn) VALUES (?)",
            [(company["inn"],) for company in companies],
        )
        # Сначала чистим зависимые таблицы, чтобы не нарушать FK при удалении компаний.
        conn.execute("DELETE FROM contacts WHERE inn NOT IN (SELECT inn FROM _pb_snapshot_inn)")
        conn.execute("DELETE FROM vacancies WHERE inn NOT IN (SELECT inn FROM _pb_snapshot_inn)")
        deleted = conn.execute(
            "DELETE FROM companies WHERE inn NOT IN (SELECT inn FROM _pb_snapshot_inn)"
        ).rowcount
        conn.execute("DROP TABLE _pb_snapshot_inn")

    conn.commit()
    return upserted, deleted


def run(xlsx_path: Path | None = None, download: bool = False, db_path: Path = DB_PATH) -> dict:
    """Запускает скачивание (опционально) и сразу импортирует файл в БД."""
    init_db(db_path)
    conn = get_conn(db_path)

    log_id = conn.execute(
        "INSERT INTO parse_log (parser, status, message, started_at) VALUES (?,?,?,?)",
        ("pb_importer", "running", "start", datetime.now().isoformat()),
    ).lastrowid
    conn.commit()

    result = {
        "downloaded": False,
        "companies_upserted": 0,
        "companies_deleted": 0,
        "error": None,
    }

    try:
        if download:
            print("Скачиваю данные с Прозрачного бизнеса...")
            xlsx_path = download_pb_xlsx()
            if xlsx_path:
                result["downloaded"] = True
            else:
                result["error"] = "Не удалось скачать файл"
                conn.execute(
                    "UPDATE parse_log SET status=?, message=?, finished_at=? WHERE id=?",
                    ("error", result["error"], datetime.now().isoformat(), log_id),
                )
                conn.commit()
                return result

        if xlsx_path is None:
            files = sorted(Path("data").glob("pb_*.xlsx"), reverse=True)
            if files:
                xlsx_path = files[0]
                print(f"Использую последний файл: {xlsx_path}")
            elif XLSX_FILE.exists():
                xlsx_path = XLSX_FILE
            else:
                result["error"] = "Нет файла для импорта"
                conn.execute(
                    "UPDATE parse_log SET status=?, message=?, finished_at=? WHERE id=?",
                    ("error", result["error"], datetime.now().isoformat(), log_id),
                )
                conn.commit()
                return result

        print(f"Читаю: {xlsx_path}")
        companies = parse_xlsx_companies(xlsx_path)
        if not companies:
            result["error"] = "В файле не найдено компаний для импорта"
            conn.execute(
                "UPDATE parse_log SET status=?, message=?, finished_at=? WHERE id=?",
                ("error", result["error"], datetime.now().isoformat(), log_id),
            )
            conn.commit()
            return result

        upserted, deleted = import_companies_to_db(
            companies=companies,
            conn=conn,
            source_file=str(xlsx_path),
            replace_snapshot=True,
        )

        result["companies_upserted"] = upserted
        result["companies_deleted"] = deleted

        print(f"Добавлено/обновлено: {upserted}")
        print(f"Удалено устаревших: {deleted}")

        conn.execute(
            "UPDATE parse_log SET status=?, message=?, rows_added=?, finished_at=? WHERE id=?",
            (
                "ok",
                f"upserted={upserted}, deleted={deleted}",
                upserted,
                datetime.now().isoformat(),
                log_id,
            ),
        )

    except Exception as exc:
        result["error"] = str(exc)
        conn.execute(
            "UPDATE parse_log SET status=?, message=?, finished_at=? WHERE id=?",
            ("error", str(exc), datetime.now().isoformat(), log_id),
        )
        print(f"Ошибка: {exc}")
    finally:
        conn.commit()
        conn.close()

    return result


if __name__ == "__main__":
    run(download=True)

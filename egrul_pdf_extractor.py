from __future__ import annotations

import os
import re
import sqlite3
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path

import requests

from db_schema import DB_PATH, get_conn, init_db

EGRUL_DIR = Path("data/egrul")
EGRUL_BASE_URL = "https://egrul.nalog.ru"
HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/123.0.0.0 Safari/537.36"
    )
}

# ИНН из имени файла: 0278945326_20260320_123944.pdf
INN_FROM_FILENAME_RE = re.compile(r"^(\d{10,12})_")

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
PHONE_NUMBER_RE = re.compile(
    r"(?:\+7|8)\s*\(?\d{3}\)?\s*\d{3}[\s\-]?\d{2}[\s\-]?\d{2}"
)
PHONE_NUMBER_STRICT_RE = re.compile(
    r"(?<!\d)(?:\+7|8)\s*\(?\d{3}\)?(?:[\s\-]|\))+\d{3}(?:[\s\-]+)\d{2}(?:[\s\-]+)\d{2}(?!\d)"
)

DIRECTOR_SECTION_RE = re.compile(
    r"сведения о лице, имеющем право без доверенности",
    re.IGNORECASE,
)

try:
    from PyPDF2 import PdfReader
except ImportError:
    PdfReader = None

try:
    import fitz  # PyMuPDF
except ImportError:
    fitz = None

try:
    import pdfplumber
except ImportError:
    pdfplumber = None


def extract_inn_from_filename(pdf_path: Path) -> str | None:
    m = INN_FROM_FILENAME_RE.match(pdf_path.name)
    return m.group(1) if m else None


def _reader_name() -> str:
    if fitz is not None:
        return "pymupdf"
    if PdfReader is not None:
        return "pypdf2"
    if pdfplumber is not None:
        return "pdfplumber"
    return "none"


def _iter_pdf_text_pages(pdf_path: Path, max_pages: int | None = 8) -> list[str]:
    """Возвращает список текстов страниц. По умолчанию читает только первые max_pages страниц."""
    if fitz is not None:
        pages: list[str] = []
        doc = fitz.open(pdf_path)  # type: ignore[arg-type]
        try:
            page_count = doc.page_count
            limit = page_count if max_pages is None else min(max_pages, page_count)
            for i in range(limit):
                pages.append(doc.load_page(i).get_text("text") or "")
        finally:
            doc.close()
        return pages

    if PdfReader is not None:
        reader = PdfReader(str(pdf_path))
        page_count = len(reader.pages)
        limit = page_count if max_pages is None else min(max_pages, page_count)
        return [(reader.pages[i].extract_text() or "") for i in range(limit)]

    if pdfplumber is None:
        raise RuntimeError("Не установлены PyPDF2 и pdfplumber")

    pages: list[str] = []
    with pdfplumber.open(pdf_path) as pdf:
        page_count = len(pdf.pages)
        limit = page_count if max_pages is None else min(max_pages, page_count)
        for i in range(limit):
            pages.append(pdf.pages[i].extract_text() or "")
    return pages


def extract_text_from_pdf(pdf_path: Path, max_pages: int | None = 8) -> str:
    """Извлекает текст из PDF. По умолчанию читает только первые 8 страниц для скорости."""
    try:
        page_texts = _iter_pdf_text_pages(pdf_path, max_pages=max_pages)
    except Exception as e:
        print(f"  Ошибка чтения PDF {pdf_path.name}: {e}")
        return ""
    return "\n".join(page_texts)


def _clean_lines(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.splitlines():
        line = re.sub(r"\s+", " ", raw).strip()
        if not line:
            continue
        if line.lower() == "выписка из егрюл":
            continue
        if "страница" in line.lower() and "огрн" in line.lower():
            continue
        lines.append(line)
    return lines


def _normalize_phone(phone: str | None) -> str | None:
    if not phone:
        return None
    digits = re.sub(r"\D", "", phone)
    if len(digits) == 11 and digits.startswith("8"):
        return "+7" + digits[1:]
    if len(digits) == 11 and digits.startswith("7"):
        return "+" + digits
    return None


def _extract_email(lines: list[str], text: str) -> str | None:
    for i, line in enumerate(lines):
        low = line.lower()
        if "e-mail" in low or "email" in low or "электрон" in low:
            m = EMAIL_RE.search(line)
            if m:
                return m.group(0).lower()
            if i + 1 < len(lines):
                m2 = EMAIL_RE.search(lines[i + 1])
                if m2:
                    return m2.group(0).lower()
    m = EMAIL_RE.search(text)
    return m.group(0).lower() if m else None


def _extract_phone(lines: list[str]) -> str | None:
    # 1) Приоритет: строки с явным упоминанием телефона/факса.
    for i, line in enumerate(lines):
        low = line.lower()
        if "телефон" in low or low.startswith("тел.") or " факс" in low:
            m = PHONE_NUMBER_RE.search(line)
            if m:
                return _normalize_phone(m.group(0))
            if i + 1 < len(lines):
                m2 = PHONE_NUMBER_RE.search(lines[i + 1])
                if m2:
                    return _normalize_phone(m2.group(0))

    # 2) Fallback: строгий паттерн по всем строкам (чтобы не путать с ОГРН/ГРН).
    for line in lines:
        m = PHONE_NUMBER_STRICT_RE.search(line)
        if m:
            normalized = _normalize_phone(m.group(0))
            if normalized:
                return normalized
    return None


def _extract_address(lines: list[str]) -> str | None:
    start_idx = -1
    for i, line in enumerate(lines):
        if re.search(r"^\d*\s*адрес юридического лица\b", line, flags=re.IGNORECASE):
            start_idx = i
            break

    if start_idx == -1:
        return None

    address_parts: list[str] = []

    first = re.sub(r"^\d+\s*", "", lines[start_idx]).strip()
    first = re.sub(r"^Адрес юридического лица\s*", "", first, flags=re.IGNORECASE).strip()
    if first:
        address_parts.append(first)

    for line in lines[start_idx + 1 :]:
        low = line.lower()
        if (
            re.match(r"^\d+\s*грн\b", low)
            or low.startswith("сведения о ")
            or low.startswith("выписка")
            or low.startswith("адрес электронной почты")
            or low.startswith("сведения о регистрации")
        ):
            break
        address_parts.append(line)

    if not address_parts:
        return None

    address = ", ".join(part.strip(" ,") for part in address_parts if part.strip(" ,"))
    address = re.sub(r"\s+,", ",", address).strip(" ,")
    return address[:300] if address else None


def _extract_director(lines: list[str]) -> str | None:
    section_start = None
    for i, line in enumerate(lines):
        if DIRECTOR_SECTION_RE.search(line):
            section_start = i
            break

    if section_start is None:
        return None

    candidates: list[str] = []
    window = lines[section_start : section_start + 220]
    stop_markers = ("сведения об ", "сведения о регистрации", "сведения об участниках")

    for line in window:
        low = line.lower()
        if any(low.startswith(marker) for marker in stop_markers):
            break

        for m in re.finditer(r"(?:Фамилия|Имя|Отчество)\s*([А-ЯЁA-Z][А-ЯЁA-Z\-]+)?", line):
            value = m.group(1)
            if value:
                candidates.append(value)

        # Частый формат в выписках: отдельные строки с ФИО в верхнем регистре.
        if re.fullmatch(r"[А-ЯЁA-Z][А-ЯЁA-Z\-]{1,60}", line):
            candidates.append(line)

        if len(candidates) >= 3:
            break

    # Убираем повторы, сохраняя порядок.
    uniq: list[str] = []
    for token in candidates:
        if token not in uniq:
            uniq.append(token)

    if len(uniq) < 2:
        return None

    parts = uniq[:3]
    return " ".join(parts)


def parse_contacts(text: str) -> dict[str, str | None]:
    lines = _clean_lines(text)
    phone = _extract_phone(lines)
    email = _extract_email(lines, text)
    address = _extract_address(lines)
    director = _extract_director(lines)

    return {
        "phone": phone,
        "email": email,
        "director_name": director,
        "address": address,
    }


def get_processed_inns(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT DISTINCT inn FROM contacts WHERE pdf_file IS NOT NULL").fetchall()
    return {r[0] for r in rows}


def get_company_inns(conn: sqlite3.Connection) -> set[str]:
    """ИНН, которые есть в таблице companies (загружены из ПБ)."""
    rows = conn.execute("SELECT inn FROM companies").fetchall()
    return {r[0] for r in rows}


def _process_pdf_for_contacts(pdf_path_str: str) -> dict:
    pdf_path = Path(pdf_path_str)
    inn = extract_inn_from_filename(pdf_path)
    if not inn:
        return {"status": "skip", "pdf": pdf_path.name, "inn": None}

    text = extract_text_from_pdf(pdf_path, max_pages=8)
    if not text:
        return {"status": "error", "pdf": pdf_path.name, "inn": inn, "error": "empty_text"}

    contacts = parse_contacts(text)

    # Полный проход дорогой, поэтому делаем его только когда контактов совсем не нашли.
    if not contacts.get("phone") and not contacts.get("email"):
        full_text = extract_text_from_pdf(pdf_path, max_pages=None)
        if full_text:
            full_contacts = parse_contacts(full_text)
            for key in ("phone", "email", "address", "director_name"):
                if not contacts.get(key):
                    contacts[key] = full_contacts.get(key)

    return {
        "status": "ok",
        "pdf": pdf_path.name,
        "inn": inn,
        "contacts": contacts,
    }


def run_extraction(egrul_dir: Path = EGRUL_DIR, db_path: Path = DB_PATH) -> dict:
    init_db(db_path)
    conn = get_conn(db_path)

    processed_inns = get_processed_inns(conn)
    company_inns = get_company_inns(conn)

    pdf_files = sorted(egrul_dir.glob("*.pdf"))
    to_process = [p for p in pdf_files if (extract_inn_from_filename(p) or "") not in processed_inns]
    workers = max(1, int(os.getenv("EGRUL_WORKERS", str(max(1, (os.cpu_count() or 2) - 1)))))

    print(f"PDF файлов в папке: {len(pdf_files)}")
    print(f"Уже обработано ИНН: {len(processed_inns)}")
    print(f"К обработке: {len(to_process)}")
    print(f"Ридер: {_reader_name()}, воркеров: {workers}")

    added = 0
    skipped = 0
    errors = 0

    log_id = conn.execute(
        "INSERT INTO parse_log (parser, status, message, started_at) VALUES (?,?,?,?)",
        ("egrul_pdf_extractor", "running", f"PDF файлов: {len(pdf_files)}", datetime.now().isoformat()),
    ).lastrowid
    conn.commit()

    writes_since_commit = 0

    try:
        if workers == 1:
            results_iter = (_process_pdf_for_contacts(str(p)) for p in to_process)
        else:
            with ProcessPoolExecutor(max_workers=workers) as ex:
                results_iter = ex.map(_process_pdf_for_contacts, (str(p) for p in to_process), chunksize=32)

        for i, item in enumerate(results_iter, start=1):
            if i % 100 == 0 or i == 1:
                print(f"  Прогресс: {i}/{len(to_process)}")

            status = item.get("status")
            if status == "skip":
                skipped += 1
                continue
            if status == "error":
                print(f"    Ошибка чтения {item.get('pdf')}: {item.get('error')}")
                errors += 1
                continue

            inn = item["inn"]
            contacts = item["contacts"]
            pdf_name = item["pdf"]

            try:
                if inn not in company_inns:
                    now = datetime.now().isoformat()
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO companies (inn, name, added_at, updated_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (inn, f"Компания ИНН {inn}", now, now),
                    )
                    company_inns.add(inn)
                    writes_since_commit += 1

                conn.execute(
                    """
                    INSERT INTO contacts (inn, phone, email, address, director_name, pdf_file, parsed_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        inn,
                        contacts["phone"],
                        contacts["email"],
                        contacts["address"],
                        contacts["director_name"],
                        pdf_name,
                        datetime.now().isoformat(),
                    ),
                )
                added += 1
                writes_since_commit += 1

                if writes_since_commit >= 200:
                    conn.commit()
                    writes_since_commit = 0

            except Exception as e:
                print(f"    Ошибка записи {pdf_name}: {e}")
                errors += 1

        conn.execute(
            """
            UPDATE parse_log
            SET status=?, message=?, rows_added=?, finished_at=?
            WHERE id=?
            """,
            (
                "ok",
                f"добавлено={added}, пропущено={skipped}, ошибок={errors}",
                added,
                datetime.now().isoformat(),
                log_id,
            ),
        )
        conn.commit()

    except Exception as e:
        conn.execute(
            "UPDATE parse_log SET status=?, message=?, finished_at=? WHERE id=?",
            ("error", str(e), datetime.now().isoformat(), log_id),
        )
        conn.commit()
        conn.close()
        raise

    conn.close()
    print(f"\nГотово. Добавлено: {added}, пропущено: {skipped}, ошибок: {errors}")
    return {"added": added, "skipped": skipped, "errors": errors}


if __name__ == "__main__":
    run_extraction()

from __future__ import annotations

import re
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable

import requests

from db_schema import DB_PATH, get_conn, init_db

HH_URL = "https://api.hh.ru/vacancies"
VLADIVOSTOK_AREA = 22  # регион Владивосток в hh.ru
SEARCH_QUERIES = [
    "системный администратор",
    "сисадмин",
    "devops",
    "network engineer",
    "linux администратор",
    "инженер сети",
]
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/123.0.0.0 Safari/537.36"
    )
}

LEGAL_WORDS = {
    "ООО", "ОАО", "ПАО", "АО", "ЗАО", "ИП", "НКО", "АНО", "НО", "ТСЖ",
    "МУП", "ГУП", "ФГУП", "ГБУ", "МБУ", "ФОНД", "ПК", "СПК", "ЖСК",
    "ОБЩЕСТВО", "ОГРАНИЧЕННОЙ", "ОТВЕТСТВЕННОСТЬЮ", "АКЦИОНЕРНОЕ",
    "ПУБЛИЧНОЕ", "НЕПУБЛИЧНОЕ", "ИНДИВИДУАЛЬНЫЙ", "ПРЕДПРИНИМАТЕЛЬ",
}
IGNORE_TOKENS = LEGAL_WORDS | {"THE", "GROUP", "COMPANY", "LTD", "LLC", "INC"}


class CompanyMatcher:
    """Быстрый приблизительный матчинг employer -> inn."""

    def __init__(self, companies: Iterable[tuple[str, str]]):
        self.records: list[tuple[str, str, set[str]]] = []
        self.by_norm: dict[str, str] = {}
        self.by_token: dict[str, set[int]] = {}

        for inn, name in companies:
            norm = normalize_company_name(name)
            if not norm:
                continue

            tokens = token_set(norm)
            idx = len(self.records)
            self.records.append((inn, norm, tokens))

            # Если дубль по norm, оставляем первую запись.
            self.by_norm.setdefault(norm, inn)

            for token in tokens:
                if len(token) < 4:
                    continue
                self.by_token.setdefault(token, set()).add(idx)

    def match(self, employer_name: str | None) -> str | None:
        if not employer_name:
            return None

        norm = normalize_company_name(employer_name)
        if not norm:
            return None

        exact = self.by_norm.get(norm)
        if exact:
            return exact

        tokens = token_set(norm)
        if not tokens:
            return None

        candidate_idxs: set[int] = set()
        for token in tokens:
            candidate_idxs.update(self.by_token.get(token, set()))

        if not candidate_idxs:
            return None

        best_inn = None
        best_score = 0.0

        for idx in candidate_idxs:
            inn, cand_norm, cand_tokens = self.records[idx]

            overlap = len(tokens & cand_tokens)
            if overlap == 0:
                continue

            # Базовый скор: доля общих токенов от меньшего набора.
            score = overlap / max(1, min(len(tokens), len(cand_tokens)))

            # Бонус за вхождение фразы.
            if norm in cand_norm or cand_norm in norm:
                score += 0.2

            if score > best_score:
                best_score = score
                best_inn = inn

        # Порог подобран консервативно, чтобы не тащить ложные совпадения.
        return best_inn if best_score >= 0.62 else None


def normalize_company_name(name: str | None) -> str:
    if not name:
        return ""

    s = name.upper().replace("Ё", "Е")
    s = re.sub(r"[\"'«»()\[\]{}.,;:!?/\\|_+=*&^%$#@~`-]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()

    tokens = [t for t in s.split() if t and t not in LEGAL_WORDS]
    return " ".join(tokens)


def token_set(norm_name: str) -> set[str]:
    return {t for t in norm_name.split() if t and t not in IGNORE_TOKENS}


def estimate_company_match_confidence(company_name: str | None, employer_name: str | None) -> int:
    """Оценивает совпадение названий компаний в процентах (0..100)."""
    a = normalize_company_name(company_name)
    b = normalize_company_name(employer_name)
    if not a or not b:
        return 0
    if a == b:
        return 100

    ta = token_set(a)
    tb = token_set(b)
    if not ta or not tb:
        return 0

    overlap = len(ta & tb)
    if overlap == 0:
        return 0

    score = overlap / max(1, min(len(ta), len(tb)))
    if a in b or b in a:
        score += 0.2

    return max(0, min(100, int(round(score * 100))))


def build_company_matcher(conn) -> CompanyMatcher:
    rows = conn.execute("SELECT inn, name FROM companies").fetchall()
    return CompanyMatcher((r[0], r[1]) for r in rows)


def backfill_vacancy_inn(conn, matcher: CompanyMatcher) -> int:
    """Проставляет inn в уже сохраненных вакансиях, где его нет."""
    rows = conn.execute(
        """
        SELECT DISTINCT company_name
        FROM vacancies
        WHERE (inn IS NULL OR inn = '')
          AND company_name IS NOT NULL
          AND company_name != ''
        """
    ).fetchall()

    updated = 0
    for row in rows:
        company_name = row[0]
        inn = matcher.match(company_name)
        if not inn:
            continue
        updated += conn.execute(
            "UPDATE vacancies SET inn=? WHERE (inn IS NULL OR inn='') AND company_name=?",
            (inn, company_name),
        ).rowcount

    return updated


def search_hh_vacancies(company_name_or_inn: str, area: int = VLADIVOSTOK_AREA) -> list[dict]:
    """Ищет вакансии по названию компании (поле company_name)."""
    params = {
        "text": company_name_or_inn,
        "field": "company_name",
        "area": area,
        "per_page": 20,
        "page": 0,
    }
    try:
        response = requests.get(HH_URL, params=params, headers=HEADERS, timeout=15)
        response.raise_for_status()
        items = response.json().get("items", [])
        return [_normalize(item) for item in items if item]
    except requests.HTTPError as e:
        details = f" | body={e.response.text[:300]}" if e.response is not None else ""
        print(f"hh.ru ошибка для '{company_name_or_inn}': {e}{details}")
        return []
    except Exception as e:
        print(f"hh.ru ошибка для '{company_name_or_inn}': {e}")
        return []


def search_hh_by_query(query: str, area: int = VLADIVOSTOK_AREA, pages: int = 3) -> list[dict]:
    """Поиск по ключевому слову в тексте вакансии."""
    results = []
    for page in range(pages):
        params = {
            "text": query,
            "area": area,
            "per_page": 50,
            "page": page,
        }
        try:
            response = requests.get(HH_URL, params=params, headers=HEADERS, timeout=15)
            response.raise_for_status()
            data = response.json()
            items = data.get("items", [])
            if not items:
                break

            results.extend([_normalize(item) for item in items])

            if page + 1 >= data.get("pages", 1):
                break
            time.sleep(0.5)
        except requests.HTTPError as e:
            details = f" | body={e.response.text[:300]}" if e.response is not None else ""
            print(f"hh.ru ошибка (query='{query}', page={page}): {e}{details}")
            break
        except Exception as e:
            print(f"hh.ru ошибка (query='{query}', page={page}): {e}")
            break
    return results


def _normalize(item: dict) -> dict:
    employer = item.get("employer") or {}
    salary = item.get("salary") or {}
    return {
        "id": int(item.get("id", 0)),
        "name": item.get("name", ""),
        "url": item.get("alternate_url", ""),
        "employer": employer.get("name", ""),
        "employer_id": employer.get("id"),
        "schedule": (item.get("schedule") or {}).get("name", ""),
        "salary_from": salary.get("from"),
        "salary_to": salary.get("to"),
        "salary_currency": salary.get("currency", ""),
        "date": (item.get("published_at") or "")[:10],
    }


def run_batch_search(db_path: Path = DB_PATH) -> dict:
    """Запускает все поисковые запросы и сохраняет вакансии в таблицу vacancies."""
    init_db(db_path)
    conn = get_conn(db_path)

    matcher = build_company_matcher(conn)
    company_names_by_inn = {
        r["inn"]: r["name"]
        for r in conn.execute("SELECT inn, name FROM companies").fetchall()
    }
    min_confidence = 60

    log_id = conn.execute(
        "INSERT INTO parse_log (parser, status, message, started_at) VALUES (?,?,?,?)",
        ("hh_search", "running", f"запросов: {len(SEARCH_QUERIES)}", datetime.now().isoformat()),
    ).lastrowid
    conn.commit()

    added = 0
    matched = 0

    for query in SEARCH_QUERIES:
        print(f"HH поиск: '{query}'")
        vacancies = search_hh_by_query(query)
        print(f"  Найдено: {len(vacancies)}")

        for vacancy in vacancies:
            try:
                inn = matcher.match(vacancy.get("employer"))
                if not inn:
                    continue

                score = estimate_company_match_confidence(
                    company_names_by_inn.get(inn, ""),
                    vacancy.get("employer"),
                )
                if score < min_confidence:
                    continue

                matched += 1

                conn.execute(
                    """
                    INSERT OR IGNORE INTO vacancies
                    (hh_vacancy_id, inn, company_name, vacancy_name, vacancy_url, schedule,
                     salary_from, salary_to, salary_currency, date_published, fetched_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        vacancy["id"],
                        inn,
                        vacancy["employer"],
                        vacancy["name"],
                        vacancy["url"],
                        vacancy.get("schedule"),
                        vacancy.get("salary_from"),
                        vacancy.get("salary_to"),
                        vacancy.get("salary_currency"),
                        vacancy.get("date"),
                        datetime.now().isoformat(),
                    ),
                )
                added += 1
            except Exception:
                pass

        conn.commit()
        time.sleep(1)

    backfilled = backfill_vacancy_inn(conn, matcher)

    conn.execute(
        "UPDATE parse_log SET status=?, message=?, rows_added=?, finished_at=? WHERE id=?",
        (
            "ok",
            f"added={added}, matched={matched}, backfilled={backfilled}",
            added,
            datetime.now().isoformat(),
            log_id,
        ),
    )
    conn.commit()
    conn.close()
    return {"added": added, "matched": matched, "backfilled": backfilled, "queries": len(SEARCH_QUERIES)}


if __name__ == "__main__":
    result = run_batch_search()
    print(f"Готово: {result}")

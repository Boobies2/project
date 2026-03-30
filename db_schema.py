import sqlite3
from pathlib import Path

DB_PATH = Path("data/companies.db")


def get_conn(db_path: Path = DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(db_path: Path = DB_PATH) -> None:
    conn = get_conn(db_path)
    conn.executescript("""
        -- Компании из Прозрачного бизнеса
        CREATE TABLE IF NOT EXISTS companies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            inn TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            region TEXT,
            okved TEXT,
            okved_name TEXT,
            status TEXT DEFAULT 'active',
            added_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_companies_inn ON companies(inn);
        CREATE INDEX IF NOT EXISTS idx_companies_added_at ON companies(added_at);

        -- Контактные данные из ЕГРЮЛ PDF
        CREATE TABLE IF NOT EXISTS contacts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            inn TEXT NOT NULL,
            phone TEXT,
            email TEXT,
            address TEXT,
            director_name TEXT,
            pdf_file TEXT,
            parsed_at TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (inn) REFERENCES companies(inn)
        );
        CREATE INDEX IF NOT EXISTS idx_contacts_inn ON contacts(inn);

        -- Вакансии с hh.ru
        CREATE TABLE IF NOT EXISTS vacancies (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            hh_vacancy_id INTEGER NOT NULL UNIQUE,
            inn TEXT,
            company_name TEXT NOT NULL,
            vacancy_name TEXT NOT NULL,
            vacancy_url TEXT,
            schedule TEXT,
            salary_from INTEGER,
            salary_to INTEGER,
            salary_currency TEXT,
            date_published TEXT,
            fetched_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_vacancies_inn ON vacancies(inn);
        CREATE INDEX IF NOT EXISTS idx_vacancies_fetched_at ON vacancies(fetched_at);

        -- Лог запусков парсеров
        CREATE TABLE IF NOT EXISTS parse_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            parser TEXT NOT NULL,
            status TEXT NOT NULL,
            message TEXT,
            rows_added INTEGER DEFAULT 0,
            started_at TEXT NOT NULL DEFAULT (datetime('now')),
            finished_at TEXT
        );

        -- Сырые данные из pb (для отслеживания изменений)
        CREATE TABLE IF NOT EXISTS pb_raw (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            inn TEXT NOT NULL,
            raw_data TEXT,
            source_file TEXT,
            imported_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
    """)

    # Миграция для legacy БД:
    # 1) нормализуем INN (убираем пробелы);
    # 2) удаляем дубли, оставляя первую запись;
    # 3) создаем уникальный индекс как дополнительную защиту.
    conn.execute("UPDATE companies SET inn = TRIM(inn) WHERE inn IS NOT NULL")
    conn.execute(
        """
        DELETE FROM companies
        WHERE rowid NOT IN (
            SELECT MIN(rowid)
            FROM companies
            GROUP BY inn
        )
        """
    )
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_companies_inn ON companies(inn)")

    conn.commit()
    conn.close()
    print(f"DB initialized: {db_path.resolve()}")


if __name__ == "__main__":
    init_db()

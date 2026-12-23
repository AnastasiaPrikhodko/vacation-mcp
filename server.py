"""Учебный MCP-сервер учёта отпусков (MVP, 2 инструмента).

Запуск: python server.py  (транспорт stdio — так его запускает VS Code)
Текущий пользователь задаётся переменной окружения VACATION_USER_ID.
"""

import os
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, Field

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

# ---------------------------------------------------------------------------
# 1. Настройки
# ---------------------------------------------------------------------------

DB_PATH = Path(__file__).parent / "vacation.db"   # база лежит рядом с сервером
BASE_DAYS = 28                                     # БП-01
PENDING_STATUSES = ("pending_manager", "pending_department_head", "pending_hr")

mcp = MCPServer(
    name="vacation",
    instructions="Сервер учёта отпусков компании «СеверСофт»: остаток дней и заявки на отпуск.",
)


def current_user_id() -> str:
    """Кто пользователь. В учебной версии — из настройки запуска, в боевой — из токена SSO."""
    return os.environ.get("VACATION_USER_ID", "E001")


# ---------------------------------------------------------------------------
# 2. База данных: создаётся при первом запуске вместе с тестовыми данными
# ---------------------------------------------------------------------------

def get_db() -> sqlite3.Connection:
    first_run = not DB_PATH.exists()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    if first_run:
        create_test_data(conn)
    return conn


def create_test_data(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE employees (
            id          TEXT PRIMARY KEY,
            full_name   TEXT NOT NULL,
            hire_date   TEXT NOT NULL,     -- ГГГГ-ММ-ДД
            extra_days  INTEGER NOT NULL,  -- доп. дни за ненормированный день (БП-02)
            manager_id  TEXT
        );
        CREATE TABLE vacation_requests (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            employee_id  TEXT NOT NULL,
            start_date   TEXT NOT NULL,
            end_date     TEXT NOT NULL,
            days         INTEGER NOT NULL,
            status       TEXT NOT NULL,
            comment      TEXT,
            created_at   TEXT NOT NULL
        );
        INSERT INTO employees VALUES
            ('E001', 'Иванова Анна',   '2025-09-01', 0, 'E003'),
            ('E002', 'Петров Игорь',   '2026-08-01', 3, 'E003'),
            ('E003', 'Смирнова Ольга', '2021-05-17', 3, NULL);
        INSERT INTO vacation_requests
            (employee_id, start_date, end_date, days, status, comment, created_at) VALUES
            ('E001', '2026-07-06', '2026-07-19', 14, 'order_issued',    NULL, '2026-06-01T10:00:00'),
            ('E001', '2027-02-02', '2027-02-06',  5, 'pending_manager', NULL, '2026-12-10T12:30:00'),
            ('E003', '2026-08-03', '2026-08-23', 21, 'order_issued',    NULL, '2026-06-15T09:00:00');
        """
    )
    conn.commit()


# ---------------------------------------------------------------------------
# 3. Бизнес-логика: считает сервер, а не модель
# ---------------------------------------------------------------------------

def full_months_between(start: date, end: date) -> int:
    months = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day < start.day:
        months -= 1
    return max(months, 0)


def calculate_balance(conn: sqlite3.Connection, employee_id: str, on_date: date) -> dict:
    emp = conn.execute("SELECT * FROM employees WHERE id = ?", (employee_id,)).fetchone()
    if emp is None:
        raise ToolError("Сотрудник не найден. Проверь настройку VACATION_USER_ID.")

    hire_date = date.fromisoformat(emp["hire_date"])
    if on_date < hire_date:
        raise ToolError("На эту дату сотрудник ещё не работал в компании. Уточни дату у пользователя.")

    entitlement = BASE_DAYS + emp["extra_days"]
    accrued = full_months_between(hire_date, on_date) * entitlement / 12   # БП-03: ~2,33 дня в месяц

    used = conn.execute(   # Решение 1б: остаток уменьшают только заявки с приказом
        "SELECT COALESCE(SUM(days), 0) FROM vacation_requests "
        "WHERE employee_id = ? AND status = 'order_issued'",
        (employee_id,),
    ).fetchone()[0]

    pending = conn.execute(
        f"SELECT COALESCE(SUM(days), 0) FROM vacation_requests "
        f"WHERE employee_id = ? AND status IN ({','.join('?' * len(PENDING_STATUSES))})",
        (employee_id, *PENDING_STATUSES),
    ).fetchone()[0]

    return {
        "balance": round(accrued - used, 1),
        "pending_days": pending,
        "annual_entitlement": entitlement,
    }


# ---------------------------------------------------------------------------
# 4. Схемы ответов: из них SDK строит outputSchema
# ---------------------------------------------------------------------------

class VacationBalance(BaseModel):
    on_date: date = Field(description="Дата, на которую посчитан остаток")
    balance: float = Field(description="Остаток дней на on_date без учёта заявок на согласовании. "
    "Если pending_days больше нуля, не называй это значение «доступно»: "
    "после согласования заявок останется balance минус pending_days.")
    pending_days: int = Field(description="Дней в заявках на согласовании; из balance не вычтены")
    annual_entitlement: int = Field(description="Дней отпуска в год: 28 или 28 + дополнительные")


class CreatedRequest(BaseModel):
    request_id: str = Field(description="Номер заявки, например R-4")
    status: str = Field(description="Статус заявки; pending_manager — ждёт руководителя")
    start_date: date
    end_date: date
    days: int = Field(description="Календарных дней включительно, без учёта праздников")
    balance_on_start: float = Field(description="Остаток дней на дату начала отпуска")
    warnings: list[str] = Field(description="Предупреждения; их нужно показать пользователю")


# ---------------------------------------------------------------------------
# 5. Инструменты. Текст в тройных кавычках становится description для модели
# ---------------------------------------------------------------------------

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def get_vacation_balance(
    on_date: Annotated[
        date | None,
        Field(description="Дата расчёта, ГГГГ-ММ-ДД. Не указывай, если нужен остаток на сегодня. "
                          "Если сотрудник планирует отпуск, укажи дату его начала."),
    ] = None,
) -> VacationBalance:
    """Возвращает остаток дней ежегодного оплачиваемого отпуска текущего пользователя на указанную дату.
    Используй, когда сотрудник спрашивает, сколько у него дней отпуска сейчас или будет к определённой дате.
    Показывает только данные самого пользователя: остаток коллеги узнать нельзя.
    Остаток считает сервер — не пересчитывай его сам. Если pending_days больше нуля,
    скажи пользователю, что эти дни в заявках на согласовании и ещё не вычтены.
        скажи пользователю, что эти дни в заявках на согласовании и ещё не вычтены.
    Не называй balance «доступным», если pending_days больше нуля: после согласования
    заявок останется balance минус pending_days — назови и это число."""
    on_date = on_date or date.today()
    with get_db() as conn:
        result = calculate_balance(conn, current_user_id(), on_date)
    return VacationBalance(on_date=on_date, **result)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                      idempotentHint=False, openWorldHint=False))
def create_vacation_request(
    start_date: Annotated[date, Field(description="Первый день отпуска, ГГГГ-ММ-ДД. Если пользователь "
                                                  "не назвал год или точную дату, уточни, не угадывай.")],
    end_date: Annotated[date, Field(description="Последний день отпуска включительно, ГГГГ-ММ-ДД.")],
    comment: Annotated[str | None, Field(max_length=500, description="Комментарий для руководителя. "
                                         "Заполняй, только если пользователь сам его продиктовал.")] = None,
) -> CreatedRequest:
    """Создаёт заявку на ежегодный оплачиваемый отпуск текущего пользователя и отправляет её руководителю.
    Не используй для вопроса об остатке дней — для него есть get_vacation_balance.
    После вызова сообщи номер заявки и покажи все предупреждения из warnings."""
    today = date.today()
    if end_date < start_date:
        raise ToolError("Дата окончания раньше даты начала. Уточни даты у пользователя.")
    if start_date <= today:
        raise ToolError("Дата начала должна быть в будущем. Уточни даты у пользователя.")

    user_id = current_user_id()
    days = (end_date - start_date).days + 1

    with get_db() as conn:
        overlap = conn.execute(
            "SELECT id, start_date, end_date FROM vacation_requests "
            "WHERE employee_id = ? AND status NOT IN ('rejected', 'withdrawn', 'cancelled') "
            "AND start_date <= ? AND end_date >= ?",
            (user_id, end_date.isoformat(), start_date.isoformat()),
        ).fetchone()
        if overlap:
            raise ToolError(
                f"Даты пересекаются с заявкой R-{overlap['id']} "
                f"({overlap['start_date']} — {overlap['end_date']}). Предложи пользователю другие даты."
            )

        balance = calculate_balance(conn, user_id, start_date)["balance"]

        warnings = []
        if days > balance:                                  # БП-05: аванс разрешён, но предупреждаем
            warnings.append(f"На дату начала накопится {balance} дн., запрошено {days}: "
                            f"{round(days - balance, 1)} дн. будут авансом.")
        if (start_date - today).days < 14:                  # БП-07: подача за 14 дней
            warnings.append("Заявка подаётся меньше чем за 14 дней до начала отпуска.")

        cursor = conn.execute(
            "INSERT INTO vacation_requests "
            "(employee_id, start_date, end_date, days, status, comment, created_at) "
            "VALUES (?, ?, ?, ?, 'pending_manager', ?, ?)",
            (user_id, start_date.isoformat(), end_date.isoformat(), days, comment,
             datetime.now().isoformat(timespec="seconds")),
        )
        request_id = f"R-{cursor.lastrowid}"

    return CreatedRequest(
        request_id=request_id, status="pending_manager", start_date=start_date,
        end_date=end_date, days=days, balance_on_start=balance, warnings=warnings,
    )


# ---------------------------------------------------------------------------
# 6. Точка входа
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    mcp.run()   # по умолчанию transport="stdio"

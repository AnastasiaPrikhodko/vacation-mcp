"""Проверка сервера без модели: запускает server.py и вызывает инструменты напрямую.

Запуск: python test_client.py
"""

import asyncio
import json
import sys
from pathlib import Path

from mcp import Client, StdioServerParameters

SERVER = StdioServerParameters(
    command=sys.executable,
    args=[str(Path(__file__).parent / "server.py")],
    env={"VACATION_USER_ID": "E001"},
)


def show(title: str, result) -> None:
    print(f"\n=== {title} ===")
    print("isError:", result.is_error)
    for block in result.content:
        print(getattr(block, "text", block))


async def main() -> None:
    async with Client(SERVER) as client:
        tools = await client.list_tools()
        print("=== Инструменты, которые видит модель ===")
        for tool in tools.tools:
            print(f"\n--- {tool.name} ---")
            print(json.dumps(tool.model_dump(by_alias=True, exclude_none=True),
                             ensure_ascii=False, indent=2))

        show("Остаток на сегодня", await client.call_tool("get_vacation_balance", {}))
        show("Остаток на 2027-07-10",
             await client.call_tool("get_vacation_balance", {"on_date": "2027-07-10"}))
        show("Заявка 2027-07-12 — 2027-07-25",
             await client.call_tool("create_vacation_request",
                                    {"start_date": "2027-07-12", "end_date": "2027-07-25"}))
        show("Та же заявка ещё раз (ожидаем ошибку пересечения)",
             await client.call_tool("create_vacation_request",
                                    {"start_date": "2027-07-12", "end_date": "2027-07-25"}))
        show("Конец раньше начала (ожидаем ошибку)",
             await client.call_tool("create_vacation_request",
                                    {"start_date": "2027-08-10", "end_date": "2027-08-01"}))


if __name__ == "__main__":
    asyncio.run(main())

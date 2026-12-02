# Продукты рядом

Локальный сервис для сравнения цен и КБЖУ, проверки скидок и составления списка покупок. Поддерживает фоновую очередь, историю адресных цен, желаемое, уведомления, покрытие каталогов и экспорт маршрутов. Доступен через HTTP и MCP. Сервис читает каталоги и сохраняет результаты локально.

## Запуск

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m grocery.server
```

Сервер слушает `127.0.0.1:8847`. Проверить запуск можно командой `curl -fsS http://127.0.0.1:8847/health`. Веб-интерфейс доступен по адресу [127.0.0.1:8847](http://127.0.0.1:8847), HTTP MCP — по `/mcp/`. Для stdio MCP используйте `.venv/bin/python -m grocery.proxy` из корня репозитория.

Для своих зон создайте `.runtime/location.json` по примеру [location.example.json](location.example.json) и перезапустите сервер. Демонстрационная зона привязана к публичному магазину. Для выбранной области можно положить собственный реестр филиалов в `.runtime/coverage-home-3km.json` с полями из `grocery/coverage-home-3km.json`. Проверенные цены берутся из локального журнала и живых каталогов.

## Фоновые чтения

Для обычного поиска доступны HTTP-адаптеры. Изолированные браузерные адаптеры используют локальную конфигурацию сети в `.runtime/background-<сеть>.json` и установленные пути к Python и браузеру. Они запускаются без окон. Сессии, ключи и собственные настройки сохраняйте в `.runtime`.

```sh
.venv/bin/python -m grocery.background_maintenance
```

Команда обрабатывает один ограниченный фоновый пакет. Её можно вызывать через локальный планировщик. На странице [очереди](http://127.0.0.1:8847/catalog-progress) видны приостановки и сохранённые позиции.

Для PDF установите `reportlab` и `Pillow`. Укажите `GROCERY_PDF_FONT_DIR` со шрифтами Noto Sans Regular и Bold или DejaVu Sans. По умолчанию PDF создаёт Python текущего окружения. Другой интерпретатор можно указать через `GROCERY_PDF_PYTHON`.

## Проверки и сопровождение

```sh
.venv/bin/python -m pip install pytest pytest-asyncio
.venv/bin/python -m pytest -q tests/test_jobs.py tests/test_dixy_catalog.py tests/test_backlog_jobs.py tests/test_background_maintenance.py
```

Состояние и критерии готовности описаны в [бэклоге](BACKLOG.md). В [замерах](docs/benchmarks/measurements.json) сохранены метрики очереди, желаемого, записи контрольной точки, восстановления и задержки ручного запроса.

Локальная резервная копия создаётся командой `.venv/bin/python -m grocery.backup`. Список аргументов доступен с `--help`. Для воспроизведения замеров подготовьте в `docs/benchmarks` локальные каталоги `snapshot` с копией тестовых данных и `before/grocery` с базовой версией. Запустите `.venv/bin/python docs/benchmarks/bench.py --source .`. Эти каталоги исключены из Git.

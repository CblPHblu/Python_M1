# Лабораторная работа №4 — Надёжность интеллектуального сервиса и релиз

**Выполнил:** Филатов Алексей Кириллович  
**Группа:** М8О-104СВ-26  
**Траектория:** Python Core, основной уровень (без углубления).

Проект продолжает лабораторные работы №1–3. Учебная система принимает сдачи, выполняет анализ, сохраняет историю, переживает имитацию аварии и позволяет преподавателю вручную фиксировать решение. **Код студентов никогда не исполняется.**

## Установка и проверка (Windows PowerShell)

Откройте корневую папку проекта (где `pyproject.toml`) и выполните:

```powershell
python -m pip install -e ".[test]"
python -m pytest -q
```

Папки `results` и SQLite-база будут созданы автоматически. Команды запускаем через `python -m`, поэтому добавлять Scripts в PATH не нужно.

## Пример сквозного сценария

```powershell
python -m school_lab.lr4_cli submit data/submissions.jsonl
python -m school_lab.lr4_cli analyze sub-001 --analyzer length --key final-demo-1
python -m school_lab.lr4_cli report sub-001
python -m school_lab.lr4_cli diagnostics
```

Команда `analyze` печатает `job_id`; команда `report` — `report_id`. Скопируйте идентификаторы из вывода:

```powershell
python -m school_lab.lr4_cli status JOB_ID
python -m school_lab.lr4_cli attempts JOB_ID
python -m school_lab.lr4_cli decide REPORT_ID --teacher teacher-01 --outcome no_issue --rationale "Проверено"
python -m school_lab.lr4_cli decisions REPORT_ID
python -m school_lab.lr4_cli feedback sub-001 --student student-01
```

`feedback` выдаёт студенту только разрешённые пояснения и последний вердикт человека, если `student_id` совпадает с владельцем сдачи. Это **учебная проверка идентификатора**, не надёжная аутентификация.

### Демонстрация восстановления

**Точка 1 — авария после вычисления, но до сохранения:**

```powershell
python -m school_lab.lr4_cli analyze sub-002 --analyzer length --key crash-demo-1 --crash before_save
python -m school_lab.lr4_cli recover
python -m school_lab.lr4_cli diagnostics
```

Первая команда специально завершается с кодом 2. Вторая открывает SQLite, помечает прерванную попытку, делает новую попытку с тем же `job_id` и сохраняет результат. При повторном `recover` новый канонический отчёт не создаётся.

**Точка 2 — авария после коммита, но до подтверждения:**

```powershell
python -m school_lab.lr4_cli analyze sub-003 --analyzer length --key crash-demo-2 --crash after_save
python -m school_lab.lr4_cli recover
python -m school_lab.lr4_cli report sub-003
```

Здесь отчёт уже сохранён и не пересчитывается после перезапуска.

**Отказ плагина и повтор:**

```powershell
python -m school_lab.lr4_cli analyze sub-003 --analyzer failing --key plugin-demo-1 --plugin-mode transient --plugin-fail-count 1
python -m school_lab.lr4_cli diagnostics
```

Плагин `failing` один раз выдаёт временную ошибку, затем возвращает валидный отчёт. `--plugin-mode permanent` покажет отсутствие автоматических повторов.

Анализатор `syntax` использует `ast.parse` для проверки Python-синтаксиса, не выполняя код. При `SyntaxError` результат — постоянная ошибка без повторов.

## Backup / restore

```powershell
python -m school_lab.lr4_cli backup results/backup.sqlite3
```

**Restore:** завершите все CLI-процессы и скопируйте резервную копию как рабочую базу, например:

```powershell
Copy-Item results/backup.sqlite3 results/restored.sqlite3
python -m school_lab.lr4_cli --db results/restored.sqlite3 diagnostics
```

Не копируйте рабочую SQLite-базу во время активной записи через обычный `Copy-Item` — используйте команду `backup`.

## Тесты, бенчмарк и wheel

```powershell
python -m pytest -q
python -m school_lab.lr4_benchmark
python -m pip wheel . --no-deps --wheel-dir dist
```

Файл `results/lr4_benchmark.json` содержит замеры. Для **отдельной проверки установки вне исходников** создайте чистую виртуальную среду в другой папке и установите wheel из `dist`; демонстрация этого шага и ограничения приведены в `REPORT.md`.

## Plugin API

Новый плагин — класс с атрибутами `analyzer_id: str`, `analyzer_version: str` и синхронным методом `analyze(submission: Submission, context: AnalysisContext) -> AnalysisReport`. Выход проверяется `validate_report`. Подключение осуществляется регистрацией фабрики, например:

```python
from school_lab.analyzers import LengthAnalyzer
from school_lab.lr4_service import ReleaseRunner

registry = {"length": LengthAnalyzer}  # можно добавить собственную фабрику
runner = ReleaseRunner(store, registry)
```

В `lr4_cli.py` фабрики собираются явно. При подключении нового плагина центральный механизм `ReleaseRunner` менять не требуется. Версия в результате должна совпадать с объявленной версией плагина.

## Состояния job и схема хранения

- `pending` — создано или ожидает повтора/восстановления;
- `running` — началась новая попытка;
- `succeeded` — отчёт атомарно сохранён;
- `failed` — постоянная ошибка или исчерпаны попытки.

В таблице `attempts` отдельно сохраняется история `running → failed / succeeded / interrupted`. Схема SQLite: `submissions` (неизменяемые входные данные), `jobs` (один запрос), `attempts` (история попыток), `reports` (по одному каноническому отчёту на job), `decisions` (неизменяемая история решений преподавателя). Уникальные ограничения стоят на `jobs.idempotency_key`, `reports.job_id` и `reports.report_id`.

**Граница транзакции:** вставка отчёта, статус `succeeded` и успешное завершение попытки выполняются в одной транзакции. При сбое до коммита нет ложного успешного статуса. Повторный запуск с тем же ключом и идентичной нагрузкой возвращает прежнее задание, с иной нагрузкой — конфликт.

## Ограничения

- Один CLI-процесс за раз; конкурентная запись и распределённые worker не реализованы.
- Учебная проверка `student_id` не является системой авторизации; `teacher_id` в CLI не аутентифицируется.
- Консольный режим синхронный; очереди и потоки ЛР3 остаются отдельным компонентом.
- Упрощённое восстановление перезапускает незавершённое задание в пределах лимита попыток.
- Внешних LLM нет, выводы анализаторов не доказывают плагиат и не назначают санкции.
- Входной код никогда не исполняется. Реальные работы, токены и пароли не включены.

Подробнее: `REPORT.md`, `AI_USAGE.md` и `config/retry.example.json`.

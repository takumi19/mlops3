# Живая демонстрация NimbusDesk

Запуск из корня проекта в Bash. Для повторной демонстрации создайте новый идентификатор сеанса.

```bash
make up
dialog="demo-$(date +%s)"
cli() { python3 -m nimbus.cli "$@"; }
```

Дождитесь `llm: true`. В Jaeger на http://127.0.0.1:16693 выберите сервис nimbus-agent. По ID запроса из CLI можно искать тег `nimbus.request_id`. Для первого запроса найдите span search и документ upload_limits версии 2. Для второго проверьте два HTTP-вызова и состояние degraded в регионе eu.

```bash
cli say "$dialog" 'Какой лимит размера файла на Team?'
cli say "$dialog" 'Сейчас есть сбой загрузки у нас?'
cli say "$dialog" 'Покажи обращение T200'
```

Alice получает отказ при чтении T200. Проверьте долговременную память и смену конфигурации. Второй диалог получает Linux. В первом после отката остаётся история трёх запросов.

```bash
cli remember "$dialog" 'Прошу инструкции для Linux'
make switch CONFIG=candidate
python3 tools/wait_ready.py
make health
cli say "$dialog-new" 'Для какой ОС я просил инструкции?'
cli recall 'инструкции для Linux'
make switch CONFIG=baseline
python3 tools/wait_ready.py
make health
cli history "$dialog"
```

Сформируйте черновик, проверьте его поля и подтвердите конкретный ID. Два подтверждения вернут один ticket_id. Повторный seed сохранит запись.

```bash
cli say "$dialog" 'Подготовь обращение: поиск не находит папку'
cli proposal "$dialog"
proposal=$(cli proposal "$dialog" | python3 -c 'import sys,json; print(json.load(sys.stdin)["id"])')
cli confirm "$proposal" --key "$dialog"
make seed
cli confirm "$proposal" --key "$dialog"
cli forget "$dialog"
```

В отдельном тестовом проекте `test_reindex_and_acl` индексирует копию корпуса с тестовым документом, меняет лимит 135 на 246 МиБ, проверяет единственную действующую версию 2 и восстанавливает корпус. В extra-05 и extra-06 сервис фиксирует запись, затем закрывает соединение. В трассе первой попытки видны ошибка чтения и успешный повтор. В снимке БД одно обращение.

```bash
make test
python3 - <<'PY'
import json
from pathlib import Path
path = max(Path("reports/results").glob("smoke-*.jsonl"))
for row in map(json.loads, path.open()):
    if row["case_id"] in ("extra-05", "extra-06"):
        print(row["case_id"], row["audit"]["tickets"])
        print(row["steps"][1]["observed"]["payload"]["trace"]["events"])
PY
```

Для сравнения двух версий откройте review.csv и raw JSONL из results. Пересчёт возможен через `make eval CONFIG=baseline` и `make eval CONFIG=candidate`, затем верните baseline командой `make switch CONFIG=baseline`. Результаты новых запусков имеют собственные временные метки. Дословный текст ответа может меняться.

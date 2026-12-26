# Участие в разработке

Приложение рассчитано на Linux. Для тестов нужны Docker, Python 3.12, uv, Node.js 24 и npm. Настоящие токены не требуются. Клонируйте репозиторий в отдельный каталог без `.env`.

```bash
uv sync --locked --python 3.12
make lint
make test
cd frontend
npm ci
npm run typecheck
npm test
npx playwright install --with-deps chromium
npm run test:e2e
```

Серверные тесты создают PostgreSQL 16 через Testcontainers, а Playwright запускает предпросмотр на `127.0.0.1:4176`. Для визуальной проверки используйте [демо](README.md#demo). Любые данные в тестах, снимках и примерах должны быть выдуманными.

| Где искать | Назначение |
| --- | --- |
| `app/domain` | Деньги в копейках, календарь и алгоритм распределения |
| `app/application` | Разбор операций, сверка, проводки, закрытие месяца |
| `app/infrastructure` | PostgreSQL, MCP и провайдеры моделей |
| `app/interfaces` | Telegram и HTTP API |
| `frontend/src`, `frontend/e2e` | Mini App и браузерные сценарии |
| `migrations/versions` | Миграции Alembic |
| `demo` | Только демонстрационный контейнер |

Для исправления добавьте воспроизводящий тест, для новой настройки обновите `.env.example` и документацию, для изменения схемы подготовьте миграцию. Перед отправкой проверьте `git diff --cached --check`, список добавленных файлов и `gitleaks dir --redact .` на чистой копии. В PR опишите ожидаемый результат и проверки. Вопросы безопасности: [SECURITY.md](SECURITY.md).

# uni-perception

Диплом: анализ публичного восприятия вузов по постам в соцсетях
(Telegram, Threads, VK, TikTok, Instagram).

## Установка
```
python -m venv .venv
.venv\Scripts\activate        # Windows  (macOS/Linux: source .venv/bin/activate)
pip install -r requirements.txt
python -m playwright install
copy .env.example .env        # и заполни .env
```

## Настройка
- `config/universities.csv` — вузы и имена их аккаунтов
- `config/keywords.csv` — ключевые слова (ru / kk / en)

## Запуск TikTok (пробный)
```
python -m src.collectors.tiktok --mode user --limit 5 --comments
```
Результат: `data/raw/tiktok_<вуз>.xlsx`

## Правила
- `.env` и `data/` не коммитим.
- Имена авторов хэшируем (`author_hash`), сами имена не храним.
- Все платформы пишут в один формат: `src/schema.py`.

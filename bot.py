import html
import json
import os
import re
import time
from pathlib import Path

import requests
from dotenv import load_dotenv
from google import genai
from google.genai import types
from playwright.sync_api import sync_playwright

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("CHAT_ID", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
KWORK_URL = (os.getenv("KWORK_URL") or "https://kwork.ru/projects?c=11").strip()
MIN_PRICE = int(os.getenv("MIN_PRICE") or "1000")
MIN_HIRE_RATE = int(os.getenv("MIN_HIRE_RATE") or "60")
MIN_SCORE = int(os.getenv("MIN_SCORE") or "7")

SEEN_FILE = Path("seen_projects.json")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def load_seen() -> set[str]:
    if SEEN_FILE.exists():
        try:
            return set(json.loads(SEEN_FILE.read_text(encoding="utf-8")))
        except Exception:
            return set()
    return set()


def save_seen(seen: set[str]) -> None:
    data = sorted(seen)[-1000:]
    SEEN_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def send_telegram(text: str, project_url: str | None = None) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if project_url:
        payload["reply_markup"] = {
            "inline_keyboard": [[{"text": "Открыть на Kwork", "url": project_url}]]
        }
    try:
        resp = requests.post(url, json=payload, timeout=15)
        if not resp.ok:
            print(f"[Telegram] Ошибка отправки: {resp.text}")
    except Exception as e:
        print(f"[Telegram] Сбой сети: {e}")


def parse_price(text: str) -> int:
    digits = re.sub(r"[^\d]", "", text)
    return int(digits) if digits else 0


def fetch_kwork_projects() -> list[dict]:
    projects = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(user_agent=USER_AGENT, locale="ru-RU")
        page = context.new_page()
        try:
            page.goto(KWORK_URL, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_selector(".want-card", timeout=15000)
            cards = page.locator(".want-card")
            count = cards.count()

            for i in range(count):
                card = cards.nth(i)
                link_el = card.locator("a[href*='/projects/']").first
                if link_el.count() == 0:
                    continue

                href = link_el.get_attribute("href") or ""
                match = re.search(r"/projects/(\d+)", href)
                if not match:
                    continue

                proj_id = match.group(1)
                full_url = href if href.startswith("http") else f"https://kwork.ru{href}"
                title = link_el.inner_text().strip()

                price_el = card.locator(".wants-card__price").first
                price_text = price_el.inner_text().strip() if price_el.count() > 0 else "0"
                price = parse_price(price_text)

                desc_el = card.locator(".wants-card__description-text").first
                description = desc_el.inner_text().strip() if desc_el.count() > 0 else ""

                card_text = card.inner_text()
                hire_match = re.search(r"Нанято:\s*(\d+)\s*%", card_text)
                hire_rate = int(hire_match.group(1)) if hire_match else 0

                projects.append({
                    "id": proj_id,
                    "title": title,
                    "url": full_url,
                    "price": price,
                    "price_text": price_text,
                    "hire_rate": hire_rate,
                    "description": description,
                })
        except Exception as e:
            print(f"[Парсер] Ошибка загрузки Kwork: {e}")
        finally:
            browser.close()

    return projects


def evaluate_with_ai(client: genai.Client, project: dict) -> dict:
    prompt = f"""
Ты оцениваешь фриланс-заказ с Kwork. Определи, сможет ли ИИ-агент для программирования (вроде Google Antigravity) выполнить эту задачу качественно и без сложной ручной рутины.

ПОДХОДИТ (can_do: true):
- Python, JS, TS, C++ скрипты, автоматизация, работа с API, JSON, CSV, Excel.
- Парсеры сайтов и данных.
- Telegram-боты, Discord-боты.
- Вёрстка лендингов, простые веб-приложения (HTML/CSS/JS/React), исправление багов.
- Чёткое техническое ТЗ, решаемое кодом.

НЕ ПОДХОДИТ (can_do: false):
- 1С, Битрикс, SAP, сложные закрытые CMS.
- Дизайн с нуля, логотипы, видеомонтаж, озвучка, копирайтинг.
- Задачи с созвонами, личным присутствием, ручным наполнением товаров, долгой поддержкой.
- Слишком размытое ТЗ без деталей.

Если can_do == true, напиши в поле proposal короткий живой отклик от имени разработчика для Kwork:
- 3–4 предложения на русском, без канцеляризмов («доброго времени суток», «с радостью выполню»).
- Упомяни конкретную деталь из задачи и коротко назови подход/стек.
- Задай 1 короткий уточняющий вопрос по делу.
- Закончи готовностью обсудить детали и приступить.
Если can_do == false, оставь proposal пустой строкой "".

Заказ:
Название: {project['title']}
Бюджет: {project['price_text']}
Описание: {project['description']}

Верни строго JSON без пояснений:
{{
  "can_do": true или false,
  "score": число от 1 до 10,
  "reason": "1-2 коротких предложения: как решить или почему не подходит",
  "proposal": "готовый текст отклика или пустая строка"
}}
"""
    try:
        response = client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.3,
            ),
        )
        return json.loads(response.text)
    except Exception as e:
        print(f"[Gemini API] Ошибка оценки заказа {project['id']}: {e}")
        return {"can_do": False, "score": 0, "reason": "Ошибка API", "proposal": ""}


def main() -> None:
    if not all([BOT_TOKEN, CHAT_ID, GEMINI_API_KEY]):
        print("Не заданы BOT_TOKEN, CHAT_ID или GEMINI_API_KEY в переменных окружения.")
        raise SystemExit(1)

    client = genai.Client(api_key=GEMINI_API_KEY)
    seen = load_seen()

    print("Проверяю новые заказы...")
    projects = fetch_kwork_projects()
    new_count = 0

    for proj in projects:
        if proj["id"] in seen:
            continue

        seen.add(proj["id"])
        save_seen(seen)
        new_count += 1

        if proj["price"] < MIN_PRICE:
            print(f"Пропуск (бюджет {proj['price']}): {proj['title']}")
            continue

        if proj["hire_rate"] < MIN_HIRE_RATE:
            print(f"Пропуск (нанято {proj['hire_rate']}%): {proj['title']}")
            continue

        result = evaluate_with_ai(client, proj)
        can_do = bool(result.get("can_do", False))
        score = int(result.get("score", 0))
        reason = str(result.get("reason", ""))
        proposal = str(result.get("proposal", "")).strip()

        print(f"[{score}/10 | {'ДА' if can_do else 'НЕТ'} | Нанято {proj['hire_rate']}%] {proj['title']}")

        if can_do and score >= MIN_SCORE:
            short_desc = proj["description"][:250]
            if len(proj["description"]) > 250:
                short_desc += "..."

            msg = (
                f"<b>{html.escape(proj['title'])}</b>\n"
                f"💰 Бюджет: {html.escape(proj['price_text'])}\n"
                f"📈 Нанято: {proj['hire_rate']}%\n"
                f"🎯 Оценка ИИ: {score}/10\n\n"
                f"<b>План:</b> {html.escape(reason)}\n\n"
                f"<i>{html.escape(short_desc)}</i>"
            )

            if proposal:
                msg += (
                    f"\n\n<b>Готовый отклик (нажми, чтобы скопировать):</b>\n"
                    f"<code>{html.escape(proposal)}</code>"
                )

            send_telegram(msg, proj["url"])

        time.sleep(2)

    if new_count == 0:
        print("Новых заказов нет.")
    else:
        print(f"Обработано новых заказов: {new_count}.")


if __name__ == "__main__":
    main()

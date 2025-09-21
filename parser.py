#!/usr/bin/env python3
"""
VK → Telegram forwarder
------------------------

Пересылает новые записи со стены сообщества ВКонтакте (event: `wall_post_new`)
в канал/чат Telegram с помощью Telegram Bot API.

Заполните переменные окружения:
  - VK_GROUP_ID      : ID сообщества (без знака «-», например 123456789)
  - VK_GROUP_TOKEN   : токен сообщества с правами Long Poll API (Manage + Wall)
  - TG_BOT_TOKEN     : токен бота Telegram (@BotFather)
  - TG_CHAT_ID       : ID чата/канала в Telegram (для канала — идентификатор с «-100»)

Запуск:
  $ pip install -r requirements.txt
  $ export VK_GROUP_ID=123456789
  $ export VK_GROUP_TOKEN=vk1.a.....
  $ export TG_BOT_TOKEN=123456:ABC...
  $ export TG_CHAT_ID=-1001234567890
  $ python vk_to_tg_forwarder.py

Примечания:
- Скрипт использует Long Poll для сообществ: groups.getLongPollServer → a_check.
- Обрабатываются: текст поста + фото (как альбом-сообщение), ссылка на оригинал.
- На случай рестартов/потерь соединения скрипт устойчив к timeouts и сам переподключается.
- Для деплоя можно использовать systemd/Docker — см. комментарии в конце файла.
"""

import os
import time
import logging
import requests
import json
from typing import Dict, List, Optional, Tuple

VK_API = "https://api.vk.com/method"
VK_API_VERSION = "5.236"  # актуальная на момент написания; при необходимости обновите
TG_API_BASE = "https://api.telegram.org/bot{token}"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("vk2tg")

class ConfigError(Exception):
    pass

# ---------------------------
# Helpers
# ---------------------------

def env(name: str) -> str:
    val = os.getenv(name)
    if not val:
        raise ConfigError(f"Не задано переменное окружение {name}")
    return val


def tg_api(token: str, method: str) -> str:
    return TG_API_BASE.format(token=token) + "/" + method


def pick_largest_photo_url(photo: Dict) -> Optional[str]:
    sizes = photo.get("sizes") or []
    # sizes — список объектов с полями type/url/width/height
    best = None
    best_area = -1
    for s in sizes:
        w, h = s.get("width", 0), s.get("height", 0)
        area = w * h
        if area > best_area and s.get("url"):
            best = s["url"]
            best_area = area
    return best


def build_post_link(owner_id: int, post_id: int) -> str:
    # Для сообществ owner_id отрицательный, ссылка формата https://vk.com/wall-<gid>_<post_id>
    gid = abs(owner_id)
    return f"https://vk.com/wall-{gid}_{post_id}"


# ---------------------------
# Telegram senders
# ---------------------------

def tg_send_message(token: str, chat_id: str, text: str, disable_web_page_preview: bool = False) -> None:
    url = tg_api(token, "sendMessage")
    data = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": "true" if disable_web_page_preview else "false",
        "parse_mode": "HTML",
    }
    r = requests.post(url, data=data, timeout=30)
    if not r.ok:
        logger.error("Telegram sendMessage error %s: %s", r.status_code, r.text)
        r.raise_for_status()


def tg_send_media_group(token: str, chat_id: str, media: List[Dict]) -> None:
    url = tg_api(token, "sendMediaGroup")
    data = {
        "chat_id": chat_id,
        "media": json.dumps(media, ensure_ascii=False),
    }
    r = requests.post(url, data=data, timeout=60)
    if not r.ok:
        logger.error("Telegram sendMediaGroup error %s: %s", r.status_code, r.text)
        r.raise_for_status()


# ---------------------------
# VK Long Poll
# ---------------------------

def vk_call(method: str, **params) -> Dict:
    params.setdefault("v", VK_API_VERSION)
    r = requests.get(f"{VK_API}/{method}", params=params, timeout=30)
    r.raise_for_status()
    data = r.json()
    if "error" in data:
        raise RuntimeError(f"VK API error: {data['error']}")
    return data["response"]


def get_longpoll_server(group_token: str, group_id: str) -> Dict[str, str]:
    resp = vk_call(
        "groups.getLongPollServer",
        group_id=group_id,
        access_token=group_token,
    )
    return {"server": resp["server"], "key": resp["key"], "ts": resp["ts"]}


def longpoll_check(server: str, key: str, ts: str, wait: int = 25) -> Dict:
    params = {"act": "a_check", "key": key, "ts": ts, "wait": wait}
    r = requests.get(server, params=params, timeout=wait + 10)
    r.raise_for_status()
    return r.json()


# ---------------------------
# Core logic
# ---------------------------

def format_post_text(obj: Dict) -> str:
    text = (obj.get("text") or "").strip()
    owner_id = obj.get("owner_id")
    post_id = obj.get("id")
    link = build_post_link(owner_id, post_id) if owner_id and post_id else ""

    # Небольшая подпись с ссылкой на оригинал
    footer = f"\n\n<i>Оригинал: <a href=\"{link}\">{link}</a></i>" if link else ""
    if text:
        return text + footer
    else:
        # Если текста нет, оставим только ссылку
        return f"Новая запись на стене.{footer}"


def collect_photo_urls(obj: Dict) -> List[str]:
    urls = []
    for att in obj.get("attachments", []):
        if att.get("type") == "photo":
            url = pick_largest_photo_url(att.get("photo", {}))
            if url:
                urls.append(url)
    return urls


def handle_wall_post_new(tg_token: str, tg_chat_id: str, post_obj: Dict) -> None:
    text = format_post_text(post_obj)
    photos = collect_photo_urls(post_obj)

    if photos:
        # Первую картинку используем с caption, остальные — просто фото
        media: List[Dict] = []
        for i, p in enumerate(photos):
            item = {"type": "photo", "media": p}
            if i == 0 and text:
                item["caption"] = text
                item["parse_mode"] = "HTML"
            media.append(item)
        # Telegram ограничивает до 10 элементов в альбоме
        tg_send_media_group(tg_token, tg_chat_id, media[:10])
    else:
        tg_send_message(tg_token, tg_chat_id, text, disable_web_page_preview=False)


def main():
    try:
        group_id = env("VK_GROUP_ID")
        group_token = env("VK_GROUP_TOKEN")
        tg_token = env("TG_BOT_TOKEN")
        tg_chat_id = env("TG_CHAT_ID")
    except ConfigError as e:
        logger.error(str(e))
        raise SystemExit(2)

    seen_posts: set[Tuple[int, int]] = set()  # (owner_id, post_id)

    while True:
        try:
            lp = get_longpoll_server(group_token, group_id)
            server, key, ts = lp["server"], lp["key"], lp["ts"]
            logger.info("Long Poll connected. Waiting for updates…")

            while True:
                data = longpoll_check(server, key, ts)

                if "failed" in data:
                    code = data["failed"]
                    logger.warning("Long Poll failed=%s — reinitializing", code)
                    # 1 — history lost; 2 — key expired; 3 — ts is invalid → все решаются получением нового сервера
                    break

                ts = data.get("ts", ts)
                updates = data.get("updates", [])
                for upd in updates:
                    if upd.get("type") == "wall_post_new":
                        obj = upd.get("object", {})
                        owner_id = obj.get("owner_id")
                        post_id = obj.get("id")
                        key_tuple = (owner_id, post_id)
                        if key_tuple in seen_posts:
                            continue
                        seen_posts.add(key_tuple)

                        try:
                            handle_wall_post_new(tg_token, tg_chat_id, obj)
                            logger.info("Forwarded post %s_%s", owner_id, post_id)
                        except Exception as e:
                            logger.exception("Failed to forward post: %s", e)
                # Небольшая пауза, чтобы не крутить цикл слишком агрессивно
                time.sleep(0.2)

        except requests.Timeout:
            logger.warning("Timeout, reconnecting in 2s…")
            time.sleep(2)
        except requests.RequestException as e:
            logger.error("Network error: %s — retry in 5s", e)
            time.sleep(5)
        except Exception as e:
            logger.exception("Unexpected error: %s — retry in 10s", e)
            time.sleep(10)


if __name__ == "__main__":
    main()

"""
# ---------------------------
# requirements.txt (создайте файл с таким содержимым)
# ---------------------------
requests>=2.32.0

# ---------------------------
# Пример unit-файла systemd (опционально)
# ---------------------------
# /etc/systemd/system/vk2tg.service
# [Unit]
# Description=VK to Telegram forwarder
# After=network.target
#
# [Service]
# Type=simple
# WorkingDirectory=/opt/vk2tg
# ExecStart=/usr/bin/python3 /opt/vk2tg/vk_to_tg_forwarder.py
# Environment=VK_GROUP_ID=123456789
# Environment=VK_GROUP_TOKEN=vk1.a....
# Environment=TG_BOT_TOKEN=123456:ABC...
# Environment=TG_CHAT_ID=-1001234567890
# Restart=always
# RestartSec=3
#
# [Install]
# WantedBy=multi-user.target
"""

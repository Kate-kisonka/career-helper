#!/usr/bin/env python3
"""Local vacancy queue. Shared filter and storage."""

import html, os, re, sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo


ROOT = Path(os.getenv("DATA_DIR", "data"))
API = "https://api.hh.ru"
QUERIES = [
    "системный администратор",
    "техническая поддержка L2",
    "внутренняя ИТ поддержка",
    "сопровождение приложений SQL",
    "Junior DevOps",
    "инженер инфраструктуры",
    "Service Desk Active Directory",
    "автоматизация внутренних инструментов",
]
MIN_NET = int(os.getenv("MIN_NET", "0"))
SKILLS = {
    "active directory": "AD",
    "windows": "Windows",
    "outlook": "Outlook",
    "vpn": "VPN",
    "rdp": "RDP",
    "zabbix": "Zabbix",
    "linux": "Linux",
    "service desk": "Service Desk",
    "сети": "сети",
    "sql": "SQL",
    "docker": "Docker",
    "traefik": "Traefik",
    "postgresql": "PostgreSQL",
}
BAD = [
    r"\bночн\w* смен",
    r"\bсутки через",
    r"\bразъездн\w*",
    r"выезд\w* к клиент",
    r"холодн\w* звон",
    r"\bкруглосуточн\w* дежур",
    r"\b24/7\b",
    r"входящ\w* звонк\w*",
    r"выездн\w* инженер",
    r"\bколл.центр\b",
]
ROLE = r"администр|поддерж|support|helpdesk|help desk|service desk|сопровожд|devops|инфраструктур|автоматизац|дежурн\w* инженер"
SENIOR = r"\b(senior|lead|teamlead|ведущий|главный|руководитель)\b"


def now():
    return datetime.now(ZoneInfo("Europe/Moscow")).isoformat(timespec="seconds")


def plain(s):
    return html.unescape(re.sub(r"<[^>]*>", " ", s or "")).lower()


def norm(s):
    return re.sub(r"[^а-яёa-z0-9]+", "", s.lower())


def db():
    ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    c = sqlite3.connect(ROOT / "jobs.sqlite3", timeout=20)
    c.row_factory = sqlite3.Row
    c.execute(
        """CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, company TEXT NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL, category TEXT, score INTEGER, notes TEXT, status TEXT, discovered TEXT, updated TEXT, proof TEXT, description TEXT, dedup TEXT UNIQUE)"""
    )
    c.commit()
    return c


def evaluate(v):
    title = v.get("name", "")
    t = title.lower()
    desc = plain(v.get("description", ""))
    text = t + " " + desc
    formats = [str(x.get("id", "")).upper() for x in v.get("work_format", []) or []]
    remote = "REMOTE" in formats or (v.get("schedule") or {}).get("id") == "remote"
    area = (v.get("area") or {}).get("id")
    if not re.search(ROLE, t) or re.search(SENIOR, t) or v.get("archived"):
        return None
    if area != "1" and not remote:
        return None
    if any(re.search(p, text) for p in BAD):
        return None  # conservative: may also match negations
    if (v.get("experience") or {}).get("id") in ("between3And6", "moreThan6"):
        return None
    salary = v.get("salary_range") or v.get("salary") or {}
    notes = []
    if salary.get("currency") == "RUR":
        factor = 0.87 if salary.get("gross") is True else 1
        lo = salary.get("from")
        hi = salary.get("to")
        if hi is not None and salary.get("gross") is not None and hi * factor < MIN_NET:
            return None
        if salary.get("gross") is None or lo is None or lo * factor < MIN_NET:
            notes.append("Уточнить зарплату на руки")
    else:
        notes.append("Уточнить зарплату и валюту")
    if remote and area != "1":
        notes.append("Проверить возможность удалёнки из Москвы")
    notes.append(
        "Фильтр по словам не гарантирует график, отсутствие звонков и разъездов"
    )
    if v.get("has_test"):
        notes.append("Тест работодателя: вручную")
    if v.get("response_letter_required"):
        notes.append("Требуется сопроводительное письмо")
    if re.search(r"devops|инфраструктур|linux", t):
        cat = "devops"
    elif re.search(r"сопровожд|приложени|application", t):
        cat = "applications"
    elif re.search(r"автоматизац|\bai\b", t):
        cat = "automation"
    elif re.search(r"администратор", t):
        cat = "sysadmin"
    else:
        cat = "support"
    matches = [label for word, label in SKILLS.items() if word in text]
    return cat, len(matches), "; ".join(notes + ["Совпадения: " + ", ".join(matches)])

"""Дневные итоги и последняя цена юаня на Московской бирже (CNYRUB_TOM) — в файлы data/.

Только стандартная библиотека Python. Запуск: python fetch.py
- data/moex_cny.csv — дневные итоги торгов с 2013 года: открытие, максимум, минимум, закрытие,
  средневзвешенная цена, число сделок (дописываются последние дни);
- data/latest.json — последняя цена юаня («завтра») и вечных фьючерсов на доллар, евро и юань, со временем сделок;
- data/fred_<серия>.csv — нефть Brent и курсы доллара из FRED (ФРС Сент-Луиса) с 2010 года, как их отдаёт FRED.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import ssl
import time
import urllib.parse
import urllib.request
from pathlib import Path

ISS = "https://iss.moex.com/iss"
SECURITY = "engines/currency/markets/selt/boards/CETS/securities/CNYRUB_TOM"
COLUMNS = ["date", "open", "high", "low", "close", "waprice", "numtrades"]
ISS_COLUMNS = ["TRADEDATE", "OPEN", "HIGH", "LOW", "CLOSE", "WAPRICE", "NUMTRADES"]
START = dt.date(2013, 1, 1)
OVERLAP = dt.timedelta(days=14)  # заново берём последние две недели — биржа иногда уточняет итоги
DATA = Path(__file__).resolve().parent / "data"
HISTORY = DATA / "moex_cny.csv"
LATEST = DATA / "latest.json"
USER_AGENT = "moex-feed/1.0 (public market data mirror)"
# Сертификат iss.moex.com выдан российским удостоверяющим центром Минцифры, которому серверы за рубежом
# по умолчанию не доверяют. Доверяем ему только здесь, для запросов к бирже: системные корневые
# сертификаты + «Russian Trusted Root CA» (SHA-256 D2:6D:2D:02:31:B7:C3:9F:92:CC:73:85:12:BA:54:10:35:19:E4:40:
# 5D:68:B5:BD:70:3E:97:88:CA:8E:CF:31, сверен с официальным файлом на gu-st.ru — Госуслуги).
CONTEXT = ssl.create_default_context()
CONTEXT.load_verify_locations(Path(__file__).resolve().parent / "certs" / "russian_trusted_root_ca.pem")


def get_json(path: str, params: dict) -> dict:
    url = f"{ISS}/{path}.json?" + urllib.parse.urlencode({**params, "iss.meta": "off"})
    for attempt in range(4):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=30, context=CONTEXT) as response:
                return json.load(response)
        except OSError:
            if attempt == 3:
                raise
            time.sleep(5 * 2**attempt)
    raise RuntimeError("unreachable")


def read_history() -> dict[str, list[str]]:
    if not HISTORY.exists():
        return {}
    with HISTORY.open(newline="") as f:
        return {row[0]: row for row in csv.reader(f) if row and row[0] != "date"}


def fetch_history(start: dt.date, end: dt.date) -> dict[str, list[str]]:
    rows, offset = {}, 0
    while True:
        block = get_json(
            f"history/{SECURITY}",
            {"from": start.isoformat(), "till": end.isoformat(), "start": offset, "iss.only": "history"},
        )["history"]
        if not block["data"]:
            return rows
        index = [block["columns"].index(c) for c in ISS_COLUMNS]
        for record in block["data"]:
            values = [record[i] for i in index]
            if values[4] in (None, 0):  # день без сделок
                continue
            rows[values[0]] = ["" if v is None else str(v) for v in values]
        offset += len(block["data"])


def update_history(today: dt.date) -> int:
    rows = read_history()
    last = max((dt.date.fromisoformat(d) for d in rows), default=None)
    start = START if last is None else last - OVERLAP
    rows.update(fetch_history(start, today))
    DATA.mkdir(exist_ok=True)
    tmp = HISTORY.with_suffix(".tmp")
    with tmp.open("w", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(COLUMNS)
        writer.writerows(rows[d] for d in sorted(rows))
    tmp.replace(HISTORY)
    return len(rows)


# «Вечные» фьючерсы на валюту (срочный рынок): торгуются до 23:50 и, когда биржа проводит торги
# выходного дня, — в выходные. Их цена — рыночный курс доллара, евро и юаня.
FUTURES = {"USD": "USDRUBF", "EUR": "EURRUBF", "CNY": "CNYRUBF"}


def _marketdata(path: str, columns: str) -> dict:
    data = get_json(path, {"iss.only": "marketdata", "marketdata.columns": columns})["marketdata"]
    return dict(zip(data["columns"], data["data"][0])) if data["data"] else {}


def update_latest() -> dict:
    spot = _marketdata(SECURITY, "LAST,TIME,UPDATETIME,SYSTIME")
    latest = {"last": spot.get("LAST"), "time": spot.get("TIME"), "updatetime": spot.get("UPDATETIME"), "systime": spot.get("SYSTIME")}
    futures = {}
    for currency, secid in FUTURES.items():
        try:
            row = _marketdata(f"engines/futures/markets/forts/securities/{secid}", "LAST,TIME,SYSTIME,TRADEDATE")
            futures[currency] = {"secid": secid, "last": row.get("LAST"), "time": row.get("TIME"),
                                 "systime": row.get("SYSTIME"), "tradedate": row.get("TRADEDATE")}  # fmt: skip
        except Exception as exc:  # noqa: BLE001 — одна бумага не должна мешать остальным
            print(f"{secid}: {type(exc).__name__}: {exc}")
    latest["futures"] = futures
    LATEST.write_text(json.dumps(latest, ensure_ascii=False) + "\n")
    return latest


# FRED: нефть Brent, юаней за доллар, долларов за евро, индекс доллара. С зарубежных облачных серверов
# FRED часто отвечает «Access Denied», поэтому бот берёт эти файлы отсюда.
FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
FRED_SERIES = ["DCOILBRENTEU", "DEXCHUS", "DEXUSEU", "DTWEXBGS"]
FRED_START = "2010-01-01"


def update_fred() -> dict[str, str]:
    """Каждая серия — отдельно: сбой одной не мешает остальным и Мосбирже. Файл меняется только на правильный CSV."""
    result = {}
    for series in FRED_SERIES:
        url = f"{FRED_URL}?" + urllib.parse.urlencode({"id": series, "cosd": FRED_START})
        try:
            for attempt in range(3):
                try:
                    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                    with urllib.request.urlopen(request, timeout=60) as response:
                        text = response.read().decode("utf-8")
                    break
                except OSError:
                    if attempt == 2:
                        raise
                    time.sleep(10 * 2**attempt)
            lines = text.strip().splitlines()
            header = lines[0].split(",") if lines else []
            if len(header) != 2 or header[1] != series or len(lines) < 100:
                raise ValueError(f"неожиданный ответ: {text[:80]!r}")
            path = DATA / f"fred_{series}.csv"
            tmp = path.with_suffix(".tmp")
            tmp.write_text(text.strip() + "\n")
            tmp.replace(path)
            result[series] = f"{len(lines) - 1} строк, последняя {lines[-1]}"
        except Exception as exc:  # noqa: BLE001
            result[series] = f"ошибка: {type(exc).__name__}: {exc}"
    return result


if __name__ == "__main__":
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=3))).date()
    # Части независимы: сбой одной (например, тайм-аут биржи) не мешает обновить остальные.
    # Задача падает, только если не удалось ничего — иначе удачные части сохраняются.
    # FRED — первым: он отвечает быстро, а биржа иногда зависает до лимита времени задачи.
    ok = 0
    for name, outcome in update_fred().items():
        print(f"FRED {name}: {outcome}", flush=True)
        ok += not outcome.startswith("ошибка")
    for title, step in (("Дней в истории", update_history), ("Последняя цена", update_latest)):
        try:
            print(f"{title}:", step(today) if step is update_history else step(), flush=True)
            ok += 1
        except Exception as exc:  # noqa: BLE001
            print(f"{title}: ошибка: {type(exc).__name__}: {exc}", flush=True)
    raise SystemExit(0 if ok else 1)

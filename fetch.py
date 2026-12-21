"""Дневные итоги и последняя цена юаня на Московской бирже (CNYRUB_TOM) — в файлы data/.

Только стандартная библиотека Python. Запуск: python fetch.py
- data/moex_cny.csv — дневные итоги торгов с 2013 года: открытие, максимум, минимум, закрытие,
  средневзвешенная цена, число сделок (дописываются последние дни);
- data/latest.json — последняя цена юаня («завтра») и вечных фьючерсов на доллар, евро и юань, со временем сделок;
- data/cbr_rates.csv, data/key_rate.csv — официальные курсы ЦБ (доллар, евро, юань) с 2010 года и ключевая ставка:
  запасной путь для бота, если сайт ЦБ не ответит его серверу.
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import ssl
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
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


# Банк России: официальные курсы и ключевая ставка — те же запросы, что делает бот.
CBR_DYNAMIC = "https://www.cbr.ru/scripts/XML_dynamic.asp"
CBR_SOAP = "https://www.cbr.ru/DailyInfoWebServ/DailyInfo.asmx"
CBR_CODES = {"USD": "R01235", "EUR": "R01239", "CNY": "R01375"}
CBR_START = dt.date(2010, 1, 1)
CBR_RATES = DATA / "cbr_rates.csv"
KEY_RATE = DATA / "key_rate.csv"
KEY_RATE_REQUEST = """<?xml version="1.0" encoding="utf-8"?>
<soap12:Envelope xmlns:soap12="http://www.w3.org/2003/05/soap-envelope">
  <soap12:Body>
    <KeyRate xmlns="http://web.cbr.ru/">
      <fromDate>{start}</fromDate>
      <ToDate>{end}</ToDate>
    </KeyRate>
  </soap12:Body>
</soap12:Envelope>"""


def cbr_request(url: str, data: bytes | None = None, headers: dict | None = None) -> bytes:
    for attempt in range(3):
        try:
            request = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})})
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read()
        except OSError:
            if attempt == 2:
                raise
            time.sleep(5 * 2**attempt)
    raise RuntimeError("unreachable")


def read_csv(path: Path, key_columns: int) -> dict[tuple, list[str]]:
    if not path.exists():
        return {}
    with path.open(newline="") as f:
        rows = [row for row in csv.reader(f) if row]
    return {tuple(row[:key_columns]): row for row in rows[1:]}


def write_csv(path: Path, header: list[str], rows: dict[tuple, list[str]]) -> None:
    DATA.mkdir(exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows[k] for k in sorted(rows))
    tmp.replace(path)


def update_cbr_rates(today: dt.date) -> int:
    """Курсы с перекрытием OVERLAP; ЦБ публикует курс на завтра заранее. Формат — как в data/ бота."""
    rows = read_csv(CBR_RATES, 2)
    last = max((dt.date.fromisoformat(d) for d, _ in rows), default=None)
    start = CBR_START if last is None else last - OVERLAP
    end = today + dt.timedelta(days=1)
    for currency, code in CBR_CODES.items():
        chunk = start
        while chunk <= end:  # по годам, чтобы не упираться в размер ответа
            chunk_end = min(dt.date(chunk.year, 12, 31), end)
            query = {"date_req1": chunk.strftime("%d/%m/%Y"), "date_req2": chunk_end.strftime("%d/%m/%Y"), "VAL_NM_RQ": code}
            root = ET.fromstring(cbr_request(f"{CBR_DYNAMIC}?" + urllib.parse.urlencode(query)))
            for record in root.iter("Record"):
                date = dt.datetime.strptime(record.get("Date"), "%d.%m.%Y").date().isoformat()
                value = float(record.findtext("Value").replace(",", ".")) / int(record.findtext("Nominal"))
                rows[(date, currency)] = [date, currency, repr(round(value, 6))]
            chunk = chunk_end + dt.timedelta(days=1)
    write_csv(CBR_RATES, ["date", "currency", "rate"], rows)
    return len(rows)


def update_key_rate(today: dt.date) -> int:
    rows = read_csv(KEY_RATE, 1)
    last = max((dt.date.fromisoformat(d) for (d,) in rows), default=None)
    start = dt.date(2013, 9, 13) if last is None else last - OVERLAP
    body = KEY_RATE_REQUEST.format(start=start.isoformat(), end=today.isoformat()).encode("utf-8")
    root = ET.fromstring(cbr_request(CBR_SOAP, body, {"Content-Type": "application/soap+xml; charset=utf-8"}))
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] != "KR":
            continue
        fields = {child.tag.rsplit("}", 1)[-1]: child.text for child in element}
        date = fields["DT"][:10]
        rows[(date,)] = [date, repr(float(fields["Rate"]))]
    write_csv(KEY_RATE, ["date", "key_rate"], rows)
    return len(rows)


if __name__ == "__main__":
    today = dt.datetime.now(dt.timezone(dt.timedelta(hours=3))).date()
    # Части независимы: сбой одной не мешает обновить остальные.
    ok = 0
    # ЦБ — первым: он отвечает быстро, а биржа иногда зависает до лимита времени шага.
    steps = (
        ("Курсы ЦБ, строк", lambda: update_cbr_rates(today)),
        ("Ключевая ставка, дней", lambda: update_key_rate(today)),
        ("Дней в истории", lambda: update_history(today)),
        ("Последняя цена", update_latest),
    )
    for title, step in steps:
        try:
            print(f"{title}:", step(), flush=True)
            ok += 1
        except Exception as exc:  # noqa: BLE001
            print(f"{title}: ошибка: {type(exc).__name__}: {exc}", flush=True)
    raise SystemExit(0 if ok else 1)

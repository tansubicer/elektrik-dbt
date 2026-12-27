"""Open-Meteo (ERA5) -> BigQuery: 7 bölgenin saatlik hava durumu.

Tablodaki son günden sonrasını indirir ve CSV dosyası olarak tablonun sonuna ekler.
Var olan satırlar güncellenmez. ERA5 birkaç gün gecikmeli yayımlanır; tamamlanmamış gün
yazılmaz, sonraki çalışmada alınır.
"""
import csv
import io
import os
import time
from datetime import date, datetime, timedelta, timezone

import requests
from google.api_core.exceptions import NotFound
from google.cloud import bigquery

URL = "https://archive-api.open-meteo.com/v1/archive"
TABLO = os.environ.get("HAVA_TABLO", "sprint-07-elektirk-projesi.dbt_tansu.hava_durumu_yeni")
ILK_GUN = date(2026, 12, 1)   # eski tablo 30.11.2026'da bitiyor
PARCA_GUN = 31                # tek istekte en fazla gün
TURKIYE = timezone(timedelta(hours=3))

DEGISKENLER = {
    "temperature_2m": "sicaklik_c",
    "cloud_cover": "bulutluluk_yuzde",
    "wind_speed_10m": "ruzgar_10m_ms",
    "wind_speed_100m": "ruzgar_100m_ms",
}

# bölge: [(il, enlem, boylam, yaklaşık il nüfusu - milyon, ağırlık olarak kullanılır)]
BOLGELER = {
    "Marmara": [("Istanbul", 41.01, 28.98, 15.7), ("Bursa", 40.19, 29.06, 3.2),
                ("Kocaeli", 40.77, 29.94, 2.1), ("Balikesir", 39.65, 27.88, 1.3)],
    "Ege": [("Izmir", 38.42, 27.14, 4.5), ("Manisa", 38.61, 27.43, 1.5),
            ("Aydin", 37.84, 27.84, 1.2), ("Denizli", 37.77, 29.09, 1.1)],
    "Akdeniz": [("Antalya", 36.90, 30.70, 2.7), ("Adana", 37.00, 35.32, 2.3),
                ("Mersin", 36.80, 34.63, 1.9), ("Hatay", 36.20, 36.16, 1.5)],
    "İç Anadolu": [("Ankara", 39.93, 32.86, 5.8), ("Konya", 37.87, 32.48, 2.3),
                   ("Kayseri", 38.73, 35.48, 1.4), ("Eskisehir", 39.78, 30.52, 0.9)],
    "Karadeniz": [("Samsun", 41.29, 36.33, 1.4), ("Trabzon", 41.00, 39.72, 0.8),
                  ("Ordu", 40.98, 37.88, 0.8), ("Zonguldak", 41.45, 31.79, 0.6)],
    "Doğu Anadolu": [("Van", 38.49, 43.38, 1.1), ("Erzurum", 39.90, 41.27, 0.7),
                     ("Malatya", 38.35, 38.31, 0.7), ("Elazig", 38.68, 39.22, 0.6)],
    "Güneydoğu Anadolu": [("Sanliurfa", 37.16, 38.79, 2.2), ("Gaziantep", 37.07, 37.38, 2.2),
                          ("Diyarbakir", 37.91, 40.24, 1.8), ("Mardin", 37.31, 40.74, 0.9)],
}
ILLER = [(bolge, *il) for bolge, iller in BOLGELER.items() for il in iller]


def indir(bas: date, son: date) -> list:
    """28 ilin saatlik verisini tek istekte alır; sıra ILLER ile aynıdır."""
    params = {
        "latitude": ",".join(str(il[2]) for il in ILLER),
        "longitude": ",".join(str(il[3]) for il in ILLER),
        "start_date": bas.isoformat(), "end_date": son.isoformat(),
        "hourly": ",".join(DEGISKENLER), "models": "era5",
        "wind_speed_unit": "ms", "timezone": "Europe/Istanbul",
    }
    hata = ""
    for deneme in range(5):
        try:
            r = requests.get(URL, params=params, timeout=120)
        except requests.RequestException as e:
            hata = str(e)
        else:
            if r.status_code == 200:
                veri = r.json()
                if len(veri) != len(ILLER):
                    raise RuntimeError(f"{len(ILLER)} il beklenirken {len(veri)} geldi")
                return veri
            hata = f"HTTP {r.status_code}: {r.text[:200]}"
            if r.status_code != 429 and r.status_code < 500:
                break
        if deneme < 4:
            time.sleep(15 * (deneme + 1))
    raise RuntimeError(f"Open-Meteo verisi alınamadı. {hata}")


def bolge_satirlari(veri: list) -> dict:
    """İl verisini nüfusla ağırlıklandırıp {gün: [satır, ...]} olarak döndürür."""
    gunler = {}
    saatler = veri[0]["hourly"]["time"]
    for bolge in BOLGELER:
        iller = [(il[4], v["hourly"]) for il, v in zip(ILLER, veri) if il[0] == bolge]
        for i, zaman in enumerate(saatler):
            gun, saat = zaman.split("T")
            satir = {"tarih": gun, "saat": saat, "bolge": bolge}
            for kaynak, kolon in DEGISKENLER.items():
                dolu = [(h[kaynak][i], nufus) for nufus, h in iller if h[kaynak][i] is not None]
                agirlik = sum(n for _, n in dolu)
                satir[kolon] = round(sum(d * n for d, n in dolu) / agirlik, 2) if dolu else None
            gunler.setdefault(gun, []).append(satir)
    return gunler


def tam_gun(satirlar: list) -> bool:
    return (len(satirlar) == 24 * len(BOLGELER)
            and all(s[k] is not None for s in satirlar for k in DEGISKENLER.values()))


SEMA = [
    bigquery.SchemaField("tarih", "DATE", mode="REQUIRED"),
    bigquery.SchemaField("saat", "TIME", mode="REQUIRED"),
    bigquery.SchemaField("bolge", "STRING", mode="REQUIRED"),
    *[bigquery.SchemaField(kolon, "FLOAT64") for kolon in DEGISKENLER.values()],
]


def son_gun(istemci):
    """Tablodaki son gün; tablo yoksa ya da boşsa None."""
    try:
        istemci.get_table(TABLO)
    except NotFound:
        return None
    return next(iter(istemci.query(f"SELECT MAX(tarih) AS son FROM `{TABLO}`").result())).son


def yeni_satirlar(bas: date, bugun: date) -> list:
    satirlar = []
    while bas < bugun:
        bit = min(bas + timedelta(days=PARCA_GUN - 1), bugun - timedelta(days=1))
        print(f"{bas} - {bit} indiriliyor")
        for gun, gun_satirlari in sorted(bolge_satirlari(indir(bas, bit)).items()):
            if not tam_gun(gun_satirlari):
                print(f"{gun} henüz tamamlanmamış, sonraki çalışmada alınacak")
                return satirlar
            satirlar += gun_satirlari
        bas = bit + timedelta(days=1)
    return satirlar


def ekle(istemci, satirlar: list):
    """Bütün satırları tek dosyada yükler: ya hepsi eklenir ya hiçbiri."""
    metin = io.StringIO()
    yazici = csv.DictWriter(metin, fieldnames=[alan.name for alan in SEMA])
    yazici.writeheader()
    yazici.writerows({**s, "saat": s["saat"] + ":00"} for s in satirlar)
    ayar = bigquery.LoadJobConfig(
        schema=SEMA, source_format=bigquery.SourceFormat.CSV, skip_leading_rows=1,
        write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
    )
    dosya = io.BytesIO(metin.getvalue().encode("utf-8"))
    istemci.load_table_from_file(dosya, TABLO, job_config=ayar).result()


def main():
    istemci = bigquery.Client(project=TABLO.split(".")[0], location="US")
    son = son_gun(istemci)
    print(f"Tablodaki son gün: {son}")
    bas = max(ILK_GUN, son + timedelta(days=1)) if son else ILK_GUN
    satirlar = yeni_satirlar(bas, datetime.now(TURKIYE).date())
    if not satirlar:
        print("Yeni tamamlanmış gün yok.")
        return
    ekle(istemci, satirlar)
    print(f"{len(satirlar)} satır eklendi: {satirlar[0]['tarih']} - {satirlar[-1]['tarih']}")


if __name__ == "__main__":
    main()

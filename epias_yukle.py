"""EPİAŞ Şeffaflık -> BigQuery: saatlik PTF, tüketim, blok teklif, işlem hacmi ve üretim.

Tablodaki son günden sonrasını indirir ve CSV dosyası olarak tablonun sonuna ekler.
Var olan satırlar güncellenmez. Sütunlar ortak "piyasa" tablosuyla aynıdır.

python epias_yukle.py                      -> yeni günleri ekler
python epias_yukle.py kontrol 2026-11-30   -> yalnızca indirir ve sütun toplamlarını yazar
"""
import csv
import io
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone

import requests
from google.api_core.exceptions import NotFound
from google.cloud import bigquery

GIRIS = "https://giris.epias.com.tr/cas/v1/tickets"
SERVIS = "https://seffaflik.epias.com.tr/electricity-service/v1/"
TABLO = os.environ.get("PIYASA_TABLO", "sprint-07-elektirk-projesi.dbt_tansu.piyasa_yeni")
ILK_GUN = date(2026, 12, 1)   # eski tablo 30.11.2026'da bitiyor
BEKLEME_GUN = 2               # son günlerin üretim verisi hâlâ düzeltiliyor olabilir
PARCA_GUN = 15                # tek istekte en fazla gün
TURKIYE = timezone(timedelta(hours=3))

# servis: {EPİAŞ alanı: tablo sütunu}
SERVISLER = {
    "markets/dam/data/mcp": {
        "price": "ptf_tl", "priceUsd": "ptf_usd", "priceEur": "ptf_eur"},
    "consumption/data/realtime-consumption": {
        "consumption": "tuketim_mwh"},
    "markets/dam/data/amount-of-block-buying": {
        "amountOfPurchasingTowardsMatchedBlock": "blok_alis_eslesen",
        "amountOfPurchasingTowardsUnMatchedBlock": "blok_alis_eslesmeyen"},
    "markets/dam/data/amount-of-block-selling": {
        "amountOfSalesTowardsMatchedBlock": "blok_satis_eslesen",
        "amountOfSalesTowardsUnMatchedBlock": "blok_satis_eslesmeyen"},
    "markets/dam/data/day-ahead-market-trade-volume": {
        "volumeOfAsk": "islem_hacmi_tl"},
    "generation/data/realtime-generation": {
        "total": "uretim_toplam", "naturalGas": "uretim_dogal_gaz",
        "dammedHydro": "uretim_barajli", "lignite": "uretim_linyit",
        "river": "uretim_akarsu", "importCoal": "uretim_ithal_komur",
        "wind": "uretim_ruzgar", "sun": "uretim_gunes",
        "fueloil": "uretim_fuel_oil", "geothermal": "uretim_jeotermal",
        "asphaltiteCoal": "uretim_asfaltit_komur", "blackCoal": "uretim_tas_komur",
        "biomass": "uretim_biyokutle", "naphta": "uretim_nafta", "lng": "uretim_lng",
        "importExport": "uretim_uluslararasi", "wasteheat": "uretim_atik_isi"},
}
KOLONLAR = [kolon for alanlar in SERVISLER.values() for kolon in alanlar.values()]
ZORUNLU = ["ptf_tl", "tuketim_mwh", "islem_hacmi_tl", "uretim_toplam"]

SEMA = [
    bigquery.SchemaField("tarih", "DATE", mode="REQUIRED"),
    bigquery.SchemaField("saat", "TIME", mode="REQUIRED"),
    *[bigquery.SchemaField(kolon, "FLOAT64") for kolon in KOLONLAR],
]


def istek(adres: str, basari: str, **ayar):
    """Geçici hatalarda yeniden dener; hata metnine giriş bilgisi yazmaz."""
    hata = ""
    for deneme in range(5):
        try:
            r = requests.post(adres, timeout=120, **ayar)
        except requests.RequestException as e:
            hata = type(e).__name__
        else:
            if r.status_code in (200, 201):
                return r
            hata = f"HTTP {r.status_code}"
            if r.status_code != 429 and r.status_code < 500:
                break
        if deneme < 4:
            time.sleep(15 * (deneme + 1))
    raise RuntimeError(f"{basari} alınamadı: {hata}")


def giris() -> str:
    r = istek(GIRIS, "EPİAŞ girişi",
              data={"username": os.environ["EPIAS_KULLANICI"], "password": os.environ["EPIAS_SIFRE"]},
              headers={"Accept": "text/plain"})
    bilet = r.text.strip()
    if not bilet.startswith("TGT-"):
        raise RuntimeError("EPİAŞ girişi beklenen yanıtı vermedi")
    return bilet


def indir(bilet: str, bas: date, son: date) -> dict:
    """Bütün servisleri {(gün, saat): satır} olarak birleştirir."""
    satirlar = {}
    govde = {"startDate": f"{bas}T00:00:00+03:00", "endDate": f"{son}T00:00:00+03:00"}
    for servis, alanlar in SERVISLER.items():
        kayitlar = istek(SERVIS + servis, servis, json=govde, headers={"TGT": bilet}).json()["items"]
        gorulen = set()
        for kayit in kayitlar:
            zaman = datetime.fromisoformat(kayit["date"]).astimezone(TURKIYE)
            saat = kayit.get("hour") or kayit.get("time")
            anahtar = (zaman.date(), int(str(saat)[:2]) if saat else zaman.hour)
            if not bas <= anahtar[0] <= son:
                continue
            if anahtar in gorulen:
                raise RuntimeError(f"{servis}: {anahtar} iki kez geldi")
            gorulen.add(anahtar)
            satir = satirlar.setdefault(anahtar, {})
            for alan, kolon in alanlar.items():
                satir[kolon] = kayit[alan]
        time.sleep(1)
    return satirlar


def tam_gun(satirlar: dict, gun: date) -> bool:
    return all(satirlar.get((gun, saat), {}).get(k) is not None for saat in range(24) for k in ZORUNLU)


def yeni_satirlar(bilet: str, bas: date, son: date) -> list:
    sonuc = []
    while bas <= son:
        bit = min(bas + timedelta(days=PARCA_GUN - 1), son)
        print(f"{bas} - {bit} indiriliyor")
        satirlar = indir(bilet, bas, bit)
        while bas <= bit:
            if not tam_gun(satirlar, bas):
                print(f"{bas} henüz tamamlanmamış, sonraki çalışmada alınacak")
                return sonuc
            sonuc += [{"tarih": bas.isoformat(), "saat": f"{saat:02d}:00:00", **satirlar[bas, saat]}
                      for saat in range(24)]
            bas += timedelta(days=1)
    return sonuc


def son_gun(istemci):
    """Tablodaki son gün; tablo yoksa ya da boşsa None."""
    try:
        istemci.get_table(TABLO)
    except NotFound:
        return None
    return next(iter(istemci.query(f"SELECT MAX(tarih) AS son FROM `{TABLO}`").result())).son


def ekle(istemci, satirlar: list):
    """Bütün satırları tek dosyada yükler: ya hepsi eklenir ya hiçbiri."""
    metin = io.StringIO()
    yazici = csv.DictWriter(metin, fieldnames=[alan.name for alan in SEMA])
    yazici.writeheader()
    yazici.writerows(satirlar)
    ayar = bigquery.LoadJobConfig(
        schema=SEMA, source_format=bigquery.SourceFormat.CSV, skip_leading_rows=1,
        write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
    )
    istemci.load_table_from_file(io.BytesIO(metin.getvalue().encode("utf-8")), TABLO, job_config=ayar).result()


def kontrol(gun: date):
    """Toplam ve saat ağırlıklı toplam: ikisi de tutuyorsa değerler doğru saatte demektir."""
    satirlar = yeni_satirlar(giris(), gun, gun)
    for kolon in KOLONLAR:
        degerler = [s.get(kolon) or 0 for s in satirlar]
        print(f"{kolon};{sum(degerler):.2f};{sum(d * (i + 1) for i, d in enumerate(degerler)):.2f}")


def main():
    if sys.argv[1:2] == ["kontrol"]:
        kontrol(date.fromisoformat(sys.argv[2]))
        return
    istemci = bigquery.Client(project=TABLO.split(".")[0], location="US")
    son = son_gun(istemci)
    print(f"Tablodaki son gün: {son}")
    bas = max(ILK_GUN, son + timedelta(days=1)) if son else ILK_GUN
    satirlar = yeni_satirlar(giris(), bas, datetime.now(TURKIYE).date() - timedelta(days=BEKLEME_GUN))
    if not satirlar:
        print("Yeni tamamlanmış gün yok.")
        return
    ekle(istemci, satirlar)
    print(f"{len(satirlar)} satır eklendi: {satirlar[0]['tarih']} - {satirlar[-1]['tarih']}")


if __name__ == "__main__":
    main()

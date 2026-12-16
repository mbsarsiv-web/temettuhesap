import os
import sys
import re
import json
import time
import base64
import calendar
import threading
import requests
from requests.adapters import HTTPAdapter
import concurrent.futures
from collections import defaultdict

GITHUB_TOKEN = os.environ.get("GH_TOKEN")
REPO = "mbsarsiv-web/temettu-bot"
DOSYA = "temettu_veri.json"
GUNCELLEME_DOSYA = "guncelleme.json"   # İş Yatırım verisinin son çekilme zamanı + değişiklik raporu (uygulama bunu gösterir)

IS_URL = "https://www.isyatirim.com.tr/_layouts/15/IsYatirim.Website/StockInfo/CompanyInfoAjax.aspx/GetSermayeArttirimlari"
IS_SAYFA = "https://www.isyatirim.com.tr/tr-tr/analiz/hisse/Sayfalar/Temettu-Ve-Sermaye-Artirimi-Tarihcesi.aspx"
TV_URL = "https://scanner.tradingview.com/turkey/scan"
FIYAT_GECMISI_URL = ("https://www.isyatirim.com.tr/_layouts/15/Isyatirim.Website/Common/Data.aspx/HisseTekil"
                     "?hisse=%s&startdate=%s&enddate=%s")
GAS_URL = "https://script.google.com/macros/s/AKfycbxo9u41oj1aXxgkuE7gTnHdeG_mzT41o3WmaYhhqNNUJi_NTDzLOmSBSnHAhfsvhOiK/exec"

GECMIS_BASLANGIC_YIL = 2018  # Tarihli temettü / bölünme kayıtları bu yıldan itibaren tutulur

# ---- Süre bütçeleri ve koruma eşikleri ----
IS_BUTCE_SN = 720            # İş Yatırım sorgularının TOPLAM süre bütçesi (12 dk)
IS_ISTEK_TIMEOUT = (5, 10)   # (bağlanma, okuma) zaman aşımı (sn)
IS_DENEME = 2                # Hisse başına deneme sayısı
IS_ISCI = 8                  # Eşzamanlı istek sayısı (WAF/rate-limit tetiklememek için dengeli)
IS_DEVRE_KESICI = 35         # Üst üste bu kadar ardışık hata olursa sorgular durdurulur
YEDEK_FIYAT_BUTCE_SN = 90    # Yedek fiyat kaynakları için toplam süre sınırı (1.5 dk)
GAS_TIMEOUT_SN = 90
HARD_LIMIT_SN = 1320         # Tüm script için sert sınır (22 dk). Aşılırsa süreç sonlandırılır.
ESKI_GUN_ESIGI = 5           # "--eskiyse" modunda: veri bu günden tazeyse çalışmadan çık
MAKS_GAS_HATA_ORANI = 0.25   # Temettü Analiz hisselerinin %25'inden fazlası çekilemezse "güncel" damgası vurma

BASLANGIC = time.time()


def log(*a):
    print(*a, flush=True)


def gecen():
    return "%ds" % int(time.time() - BASLANGIC)


def sert_sinir_basla():
    """Script HARD_LIMIT_SN'yi aşarsa süreci zorla sonlandırır (30 dk GitHub sınırına takılmaz)."""
    def _bitir():
        log("KRITIK: toplam sure siniri (%d sn) asildi, surec sonlandiriliyor." % HARD_LIMIT_SN)
        os._exit(3)
    t = threading.Timer(HARD_LIMIT_SN, _bitir)
    t.daemon = True
    t.start()


def parse_sayi(val):
    if val is None:
        return 0.0
    if isinstance(val, bool):
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace("%", "").replace("TL", "").replace(" ", "")
    if s == "":
        return 0.0
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return 0.0


def sayi_metni(x):
    """Gereksiz sıfırları atılmış sayı metni (JSON'u küçük tutmak için)."""
    return ("%.6f" % x).rstrip("0").rstrip(".")


_TR_HARITA = str.maketrans("İıŞşĞğÜüÖöÇç", "IISSGGUUOOCC")


def norm(s):
    """Türkçe harfleri sadeleştirip büyük harfe çevirir (başlık/alan adı karşılaştırmaları için)."""
    return str(s).translate(_TR_HARITA).upper().strip()


def parse_tarih(val):
    if val is None:
        return 0, ""

    if isinstance(val, (int, float)) and not isinstance(val, bool):
        if abs(val) > 1e11:
            t = time.gmtime(val / 1000.0)
            if t.tm_year < 1990:
                return 0, ""
            return (t.tm_year * 10000 + t.tm_mon * 100 + t.tm_mday,
                    "%02d.%02d.%04d" % (t.tm_mday, t.tm_mon, t.tm_year))
        return 0, ""

    s = str(val).strip()
    if not s:
        return 0, ""

    m = re.search(r"Date\((-?\d+)\)", s)
    if m:
        t = time.gmtime(int(m.group(1)) // 1000)
        if t.tm_year < 1990:
            return 0, ""
        return (t.tm_year * 10000 + t.tm_mon * 100 + t.tm_mday,
                "%02d.%02d.%04d" % (t.tm_mday, t.tm_mon, t.tm_year))

    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return y * 10000 + mo * 100 + d, "%02d.%02d.%04d" % (d, mo, y)

    m = re.search(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})", s)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return y * 10000 + mo * 100 + d, "%02d.%02d.%04d" % (d, mo, y)

    if re.fullmatch(r"\d{8}", s):
        y, mo, d = int(s[:4]), int(s[4:6]), int(s[6:])
        return y * 10000 + mo * 100 + d, "%02d.%02d.%04d" % (d, mo, y)

    return 0, ""


# ----------------------------------------------------------------------
# FİYAT KAYNAKLARI
# ----------------------------------------------------------------------
def _tv_tara(session, turler):
    payload = {
        "columns": ["name", "close"],
        "filter": [{"left": "type", "operation": "in_range", "right": turler}],
        "range": [0, 1500],
    }
    sonuc = {}
    try:
        r = session.post(TV_URL, json=payload, timeout=20)
        js = r.json()
        for item in js.get("data", []):
            kod = str(item["d"][0]).replace("BIST:", "").strip().upper()
            fiyat = item["d"][1]
            if fiyat:
                sonuc[kod] = float(fiyat)
    except Exception as e:
        log("TradingView (%s) HATA:" % ",".join(turler), repr(e))
    return sonuc


def fiyatlari_cek(session):
    fiyatlar = _tv_tara(session, ["stock"])
    log("TradingView hisse fiyat sayisi:", len(fiyatlar))

    for tur in (["fund"], ["dr"]):
        ek = _tv_tara(session, tur)
        yeni = 0
        for k, v in ek.items():
            if k not in fiyatlar:
                fiyatlar[k] = v
                yeni += 1
        if ek:
            log("TradingView ek tur %s: +%d" % (tur[0], yeni))
    return fiyatlar


def sektorleri_cek(session):
    """TradingView'dan sektör (sector) ve alt sektör (industry). Fiyat sorgusundan AYRI yapılır."""
    sonuc = {}
    for kolonlar in (["name", "sector", "industry"], ["name", "sector"]):
        payload = {
            "columns": kolonlar,
            "filter": [{"left": "type", "operation": "in_range", "right": ["stock"]}],
            "range": [0, 1500],
        }
        try:
            r = session.post(TV_URL, json=payload, timeout=20)
            if r.status_code != 200:
                log("TradingView sektor HTTP:", r.status_code, kolonlar)
                continue
            for item in r.json().get("data", []):
                d = item["d"]
                kod = str(d[0]).replace("BIST:", "").strip().upper()
                sektor = d[1] if len(d) > 1 else None
                sanayi = d[2] if len(d) > 2 else None
                if sektor:
                    sonuc[kod] = {"sektor": str(sektor), "sanayi": str(sanayi) if sanayi else ""}
            if sonuc:
                break
        except Exception as e:
            log("TradingView sektor HATA:", repr(e))
    log("Sektor bilgisi alinan hisse sayisi:", len(sonuc))
    return sonuc


def yahoo_fiyat(kod):
    url = "https://query2.finance.yahoo.com/v8/finance/chart/%s.IS?interval=1d&range=5d" % kod
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        if r.status_code != 200:
            return 0.0
        res = r.json().get("chart", {}).get("result") or []
        if not res:
            return 0.0
        meta = res[0].get("meta", {})
        p = meta.get("regularMarketPrice")
        if p and float(p) > 0:
            return float(p)
        kapanislar = (res[0].get("indicators", {}).get("quote") or [{}])[0].get("close") or []
        for v in reversed(kapanislar):
            if v:
                return float(v)
    except Exception:
        pass
    return 0.0


def isyatirim_fiyat(kod):
    bit = time.strftime("%d-%m-%Y", time.gmtime())
    bas = time.strftime("%d-%m-%Y", time.gmtime(time.time() - 25 * 86400))
    hdr = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "Accept": "application/json, text/plain, */*",
        "Referer": IS_SAYFA,
    }
    for sembol in (kod + ".E", kod):
        try:
            r = requests.get(FIYAT_GECMISI_URL % (sembol, bas, bit), headers=hdr, timeout=10)
            if r.status_code != 200:
                continue
            js = r.json()
            rows = js.get("value") if isinstance(js, dict) else js
            if not rows:
                continue
            en_yeni, fiyat = 0, 0.0
            for row in rows:
                if not isinstance(row, dict):
                    continue
                ti = 0
                for k, v in row.items():
                    if "TARIH" in str(k).upper():
                        ti, _ = parse_tarih(v)
                        break
                p = 0.0
                for k, v in row.items():
                    if "KAPANIS" in str(k).upper():
                        p = parse_sayi(v)
                        break
                if p <= 0:
                    for k in ("HGDG_AOF", "AOF"):
                        if k in row:
                            p = parse_sayi(row[k])
                            break
                if p > 0 and ti >= en_yeni:
                    en_yeni, fiyat = ti, p
            if fiyat > 0:
                return fiyat
        except Exception:
            continue
    return 0.0


def eksik_fiyatlari_tamamla(kodlar, fiyatlar, oncelik=()):
    eksik = sorted((k for k in kodlar if k not in fiyatlar), key=lambda k: (k not in oncelik, k))
    if not eksik:
        return
    log("Fiyati eksik hisse sayisi:", len(eksik), "->", ", ".join(eksik[:40]))
    baslangic = time.time()
    bulunan = 0
    for kod in eksik:
        if time.time() - baslangic > YEDEK_FIYAT_BUTCE_SN:
            log("Yedek fiyat suresi doldu.")
            break
        p = yahoo_fiyat(kod)
        kaynak = "yahoo"
        if p <= 0:
            p = isyatirim_fiyat(kod)
            kaynak = "isyatirim"
        if p > 0:
            fiyatlar[kod] = p
            bulunan += 1
            log("  yedek fiyat: %s = %s (%s)" % (kod, p, kaynak))
        time.sleep(0.2)
    kalan = [k for k in eksik if k not in fiyatlar]
    log("Yedek kaynaklarla bulunan:", bulunan, "| hala fiyati olmayan:", ", ".join(kalan[:40]) if kalan else "yok")


# ----------------------------------------------------------------------
# "TEMETTÜ ANALİZ" kaynağındaki hisse kodları + "Bedelsiz" sütunu
# ----------------------------------------------------------------------
def gas_tarih_int(val, yil):
    """Satırdaki tam tarih varsa onu, yalnızca yıl varsa o yılın 30 Haziran'ını döndürür."""
    t, _ = parse_tarih(val)
    if t > 0:
        return t
    return yil * 10000 + 630


def gas_bedelsiz_tara(tablo, sonuc):
    """Başlığında KOD, (YIL/TARIH) ve BEDEL(SIZ) geçen herhangi bir tablodan bedelsiz oranlarını ekler."""
    if not isinstance(tablo, list) or len(tablo) < 2 or not isinstance(tablo[0], list):
        return 0
    bas = [norm(x) for x in tablo[0]]
    kod_i = next((i for i, b in enumerate(bas) if b == "KOD"), None)
    bd_i = next((i for i, b in enumerate(bas) if "BEDEL" in b), None)
    tar_i = next((i for i, b in enumerate(bas) if b in ("YIL", "TARIH")), None)
    if kod_i is None or bd_i is None or tar_i is None:
        return 0
    eklenen = 0
    for satir in tablo[1:]:
        if not isinstance(satir, list) or len(satir) <= max(kod_i, bd_i, tar_i):
            continue
        kod = str(satir[kod_i] or "").strip().upper()
        oran = parse_sayi(satir[bd_i])
        if not kod or oran <= 0:
            continue
        m = re.search(r"(19|20)\d\d", str(satir[tar_i]))
        if not m:
            continue
        t = gas_tarih_int(satir[tar_i], int(m.group(0)))
        d = sonuc.setdefault(kod, {})
        d[t] = max(d.get(t, 0.0), oran)
        eklenen += 1
    return eklenen


def gas_verisi(session):
    """(hisse_kodlari, {kod: {tarih_int: bedelsiz_oran}}) döndürür."""
    try:
        r = session.get(GAS_URL + "?t=%d" % int(time.time()), timeout=GAS_TIMEOUT_SN)
        js = r.json()
        tablo = js.get("anaTablo") or []
        kodlar = set()
        for satir in tablo[1:]:
            if satir and satir[0] is not None:
                k = str(satir[0]).strip().upper()
                if k:
                    kodlar.add(k)
        log("Temettu Analiz kaynagindaki hisse sayisi:", len(kodlar))

        bol = {}
        if isinstance(js, dict):
            log("GAS tablo anahtarlari:", ", ".join(str(k) for k in js.keys()))
            for anahtar, deger in js.items():
                if anahtar == "anaTablo":
                    continue
                if isinstance(deger, list) and deger and isinstance(deger[0], list):
                    n = gas_bedelsiz_tara(deger, bol)
                    log("GAS '%s' tablosu basliklari: %s | bedelsiz satiri: %d" %
                        (anahtar, [str(x) for x in deger[0]], n))
        log("GAS'ta bedelsiz kaydi olan hisse sayisi:", len(bol))
        return kodlar, bol
    except Exception as e:
        log("Temettu Analiz kaynagi okunamadi (yedek kullanilmayacak):", repr(e))
        return set(), {}


# ----------------------------------------------------------------------
# İş Yatırım temettü verisi (süre bütçeli, bağlantı havuzlu, ardışık-hata korumalı)
# ----------------------------------------------------------------------
def is_yatirim_satirlari(kodlar):
    tum_satirlar = []
    basarisiz = {}
    kilit = threading.Lock()
    durum = {"ok": 0, "ardisik_hata": 0, "dur": False, "biten": 0}
    bitis = time.time() + IS_BUTCE_SN
    yerel = threading.local()

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Content-Type": "application/json; charset=UTF-8",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": "https://www.isyatirim.com.tr",
        "Referer": IS_SAYFA,
    }

    def oturum():
        s = getattr(yerel, "s", None)
        if s is None:
            s = requests.Session()
            adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4)
            s.mount("https://", adapter)
            s.mount("http://", adapter)
            yerel.s = s
        return s

    def satirlari_ayikla(js):
        if isinstance(js, list):
            return js
        if not isinstance(js, dict):
            return None
        data = js.get("value") or js.get("d") or js
        if isinstance(data, str):
            data = json.loads(data)
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for v in data.values():
                if isinstance(v, list):
                    return v
        return None

    def fetch_hisse(kod):
        if durum["dur"] or time.time() > bitis:
            with kilit:
                basarisiz[kod] = "sure/durdurma nedeniyle atlandi"
                durum["biten"] += 1
            return []

        payload = {
            "hisseKodu": kod,
            "hisseTanimKodu": "",
            "yil": 0,
            "zaman": "HEPSI",
            "endeksKodu": "",
            "sektorKodu": "",
        }
        son_hata = "bilinmiyor"
        for deneme in range(IS_DENEME):
            if durum["dur"] or time.time() > bitis:
                son_hata = "sure doldu"
                break
            try:
                r = oturum().post(IS_URL, json=payload, headers=headers, timeout=IS_ISTEK_TIMEOUT)
                if r.status_code == 200:
                    liste = satirlari_ayikla(r.json())
                    with kilit:
                        durum["ok"] += 1
                        durum["ardisik_hata"] = 0
                        durum["biten"] += 1
                    return liste if liste is not None else []
                son_hata = "HTTP %d" % r.status_code
            except Exception as e:
                son_hata = repr(e)[:120]
            time.sleep(0.8 + deneme)

        with kilit:
            basarisiz[kod] = son_hata
            durum["ardisik_hata"] += 1
            durum["biten"] += 1
            if durum["ardisik_hata"] >= IS_DEVRE_KESICI and not durum["dur"]:
                durum["dur"] = True
                log("UYARI: ust uste %d ardisik hata olustu, sorgular durduruluyor (son hata: %s)." %
                    (durum["ardisik_hata"], son_hata))
        return []

    log("Is Yatirim'dan %d hisse icin veri cekiliyor (sure butcesi %d sn, %d isci)..." %
        (len(kodlar), IS_BUTCE_SN, IS_ISCI))

    ex = concurrent.futures.ThreadPoolExecutor(max_workers=IS_ISCI)
    try:
        futures = {ex.submit(fetch_hisse, k): k for k in kodlar}
        sayac = 0
        for f in concurrent.futures.as_completed(futures):
            sayac += 1
            try:
                res = f.result()
                if res:
                    tum_satirlar.extend(res)
            except Exception:
                pass
            if sayac % 100 == 0:
                log("  ilerleme: %d/%d (basarili %d, basarisiz %d) [%s]" %
                    (sayac, len(kodlar), durum["ok"], len(basarisiz), gecen()))
            if durum["dur"] or time.time() > bitis:
                for bekleyen, k in futures.items():
                    if not bekleyen.done():
                        bekleyen.cancel()
                        basarisiz.setdefault(k, "sure/durdurma nedeniyle atlandi")
                break
    finally:
        ex.shutdown(wait=False, cancel_futures=True)

    log("Is Yatirim: %d satir alindi | basarili istek %d | basarisiz hisse %d [%s]" %
        (len(tum_satirlar), durum["ok"], len(basarisiz), gecen()))
    if basarisiz:
        ozet = {}
        for h in basarisiz.values():
            ozet[h] = ozet.get(h, 0) + 1
        for h, n in sorted(ozet.items(), key=lambda x: -x[1])[:6]:
            log("  hata turu: %s -> %d hisse" % (h, n))
        log("  ornek hisseler:", ", ".join(sorted(basarisiz.keys())[:15]))

    return tum_satirlar, basarisiz


def kod_tarih(satir):
    kod = str(satir.get("SHHE_HS_KODU") or satir.get("HISSE_KODU") or "").strip().upper()
    t_int, t_str = parse_tarih(satir.get("SHHE_TARIH"))
    if t_int <= 0:
        t_int, t_str = parse_tarih(satir.get("TARIH"))
    return kod, t_int, t_str


def satiri_coz(satir):
    kod, t_int, t_str = kod_tarih(satir)
    oran = parse_sayi(satir.get("SHHE_NAKIT_TM_ORAN"))
    hb = oran / 100.0 if oran > 0 else 0.0
    return kod, t_int, t_str, hb


def alan_sinifi(k):
    n = norm(k)
    if "BDLI" in n or "BEDELLI" in n:
        return "bedelli"
    if "NAKIT" in n or "HS_BRUT" in n or "HISSE_BASI" in n:
        return "nakit"
    if "BDLZ" in n or "BEDELSIZ" in n:
        return "bedelsiz"
    if "DIGER" in n or "_DGR" in n or "DGR_" in n or "_DIG_" in n:
        return "diger"
    if "SERMAYE" in n:
        return "sermaye"
    return ""


def bedelsiz_orani(satir):
    toplam, alt = [], []
    for k, v in satir.items():
        sinif = alan_sinifi(k)
        n = norm(k)
        val = parse_sayi(v)
        if val <= 0:
            continue
        if sinif == "bedelsiz" and "ORAN" in n:
            if any(x in n for x in ("_IK_", "_TM_")):
                alt.append(val)
            else:
                toplam.append(val)
        elif sinif == "diger":
            alt.append(val)
    return max(max(toplam) if toplam else 0.0, sum(alt))


def sermaye_degeri(satir):
    degerler = [parse_sayi(v) for k, v in satir.items() if alan_sinifi(k) == "sermaye"]
    return max(degerler) if degerler else 0.0


def bedelli_durumu(satir):
    var, pozitif = False, False
    for k, v in satir.items():
        if alan_sinifi(k) == "bedelli":
            var = True
            if parse_sayi(v) > 0:
                pozitif = True
    return var, pozitif


def temettu_kayitlari(satirlar):
    ham = {}
    for satir in satirlar:
        if not isinstance(satir, dict):
            continue
        kod, t_int, t_str, hb = satiri_coz(satir)
        if not kod or hb <= 0 or t_int <= 0:
            continue
        ham.setdefault(kod, {})[(t_int, round(hb, 6))] = t_str
    return ham


def bolunme_kayitlari(satirlar):
    sonuc = {}
    sermaye = {}
    bedelli = {}
    if satirlar and isinstance(satirlar[0], dict):
        log("Ornek satir alanlari:", ", ".join(sorted(str(k) for k in satirlar[0].keys())))
        log("Alan siniflari:", ", ".join("%s=%s" % (k, alan_sinifi(k) or "-") for k in sorted(satirlar[0].keys())))

    for satir in satirlar:
        if not isinstance(satir, dict):
            continue
        kod, t_int, _ = kod_tarih(satir)
        if not kod or t_int <= 0:
            continue
        sm = sermaye_degeri(satir)
        if sm > 0:
            d = sermaye.setdefault(kod, {})
            d[t_int] = max(d.get(t_int, 0.0), sm)
        var, poz = bedelli_durumu(satir)
        eski = bedelli.setdefault(kod, {}).get(t_int, (False, False))
        bedelli[kod][t_int] = (eski[0] or var, eski[1] or poz)
        oran = bedelsiz_orani(satir)
        if oran > 0:
            d = sonuc.setdefault(kod, {})
            d[t_int] = max(d.get(t_int, 0.0), oran)

    sutundan = len(sonuc)
    turetilen = 0
    for kod, sm in sermaye.items():
        onceki = 0.0
        for t in sorted(sm):
            cap = sm[t]
            if onceki > 0 and cap > onceki * 1.0001:
                liste_oran = sonuc.get(kod, {}).get(t, 0.0)
                oran_cap = (cap / onceki - 1.0) * 100.0
                var, poz = bedelli.get(kod, {}).get(t, (False, False))
                if liste_oran <= 0:
                    if var and not poz:
                        sonuc.setdefault(kod, {})[t] = round(oran_cap, 4)
                        turetilen += 1
                        log("  sermayeden turetilen bedelsiz: %s %d %%%.2f" % (kod, t, oran_cap))
                elif abs(liste_oran - oran_cap) > max(1.0, liste_oran * 0.02):
                    log("  UYARI oran farki: %s %d sutun=%%%.2f sermaye=%%%.2f" % (kod, t, liste_oran, oran_cap))
            if cap > 0:
                onceki = cap

    log("Is Yatirim bedelsiz bolunme kaydi olan hisse: %d (sutundan %d, sermayeden eklenen kayit %d)" %
        (len(sonuc), sutundan, turetilen))
    for ornek in ("FROTO", "ISMEN", "AKSA", "TUPRS"):
        if ornek in sonuc:
            log("  %s bedelsiz: %s" % (ornek, ", ".join("%d:%%%.2f" % (t, o) for t, o in sorted(sonuc[ornek].items()))))
    return sonuc


def bolunmeleri_birlestir(isy, gas_bol):
    sonuc = {k: dict(v) for k, v in isy.items() if v}
    gas_eklenen = 0
    for kod, d in gas_bol.items():
        if kod not in sonuc and d:
            sonuc[kod] = dict(d)
            gas_eklenen += 1
    log("Bolunme kaynagi: Is Yatirim %d hisse, Temettu Analiz (ek) %d hisse" % (len(sonuc) - gas_eklenen, gas_eklenen))
    return sonuc


def gecmis_metinleri(kod, kayitlar, bolunmeler):
    alt = GECMIS_BASLANGIC_YIL * 10000
    tem = sorted(k for k in (kayitlar or {}) if k[0] >= alt)
    bol = sorted((t, o) for t, o in (bolunmeler.get(kod) or {}).items() if t >= alt)
    return (",".join("%d:%s" % (t, sayi_metni(hb)) for t, hb in tem),
            ",".join("%d:%s" % (t, sayi_metni(o)) for t, o in bol))


def veriyi_hazirla(ham, fiyatlar, gas, sektorler=None, bolunmeler=None):
    sektorler = sektorler or {}
    bolunmeler = bolunmeler or {}
    sonuc = {}
    atlanan = 0

    for kod, kayitlar in ham.items():
        fiyat = fiyatlar.get(kod, 0.0)
        if fiyat <= 0 and kod not in gas:
            atlanan += 1
            continue

        yillik = {}
        for (t_int, hb), t_str in kayitlar.items():
            yillik.setdefault(t_int // 10000, []).append((t_int, hb, t_str))

        son_yil = max(yillik.keys())
        odemeler = sorted(yillik[son_yil])
        toplam = sum(o[1] for o in odemeler)
        tem_m, bol_m = gecmis_metinleri(kod, kayitlar, bolunmeler)

        sonuc[kod] = {
            "tarih": odemeler[-1][2],
            "hisse_basi_tl": round(toplam, 4),
            "fiyat": round(fiyat, 4),
            "yil": son_yil,
            "odeme_sayisi": len(odemeler),
            "tarihler": [o[2] for o in odemeler],
            "sektor": sektorler.get(kod, {}).get("sektor", ""),
            "sanayi": sektorler.get(kod, {}).get("sanayi", ""),
            "temettuler": tem_m,
            "bolunmeler": bol_m,
        }

    sadece_fiyat = 0
    for kod in gas:
        if kod in sonuc:
            continue
        fiyat = fiyatlar.get(kod, 0.0)
        if fiyat > 0:
            _, bol_m = gecmis_metinleri(kod, {}, bolunmeler)
            sonuc[kod] = {
                "tarih": "",
                "hisse_basi_tl": 0.0,
                "fiyat": round(fiyat, 4),
                "yil": 0,
                "odeme_sayisi": 0,
                "tarihler": [],
                "sektor": sektorler.get(kod, {}).get("sektor", ""),
                "sanayi": sektorler.get(kod, {}).get("sanayi", ""),
                "temettuler": "",
                "bolunmeler": bol_m,
            }
            sadece_fiyat += 1

    log("Fiyati olmadigi icin atlanan (listede olmayan) hisse:", atlanan)
    log("Yalnizca fiyat eklenen hisse:", sadece_fiyat)
    return sonuc


def eski_kayitlari_koru(veri, eski_veri, ham, basarisiz, hedef_kodlar, fiyatlar, sektorler):
    """Çekilemeyen hisselerin önceki temettü/bölünme kayıtlarını korur; fiyat ve sektör bilgisini yine de yeniler."""
    if not isinstance(eski_veri, dict) or not eski_veri:
        return 0
    hedef = set(hedef_kodlar)
    korunacak = set(k for k in basarisiz if k in eski_veri)
    for kod, e in eski_veri.items():
        if kod in hedef and kod not in ham and isinstance(e, dict) and (e.get("temettuler") or e.get("bolunmeler")):
            korunacak.add(kod)

    korunan = 0
    for kod in sorted(korunacak):
        e = eski_veri.get(kod)
        if not isinstance(e, dict):
            continue
        if not (e.get("temettuler") or e.get("bolunmeler") or (e.get("hisse_basi_tl") or 0) > 0):
            continue
        yeni = dict(e)
        mevcut = veri.get(kod) or {}
        fiyat = fiyatlar.get(kod, 0.0) or mevcut.get("fiyat") or e.get("fiyat") or 0.0
        yeni["fiyat"] = round(float(fiyat), 4)
        sk = sektorler.get(kod)
        if sk and sk.get("sektor"):
            yeni["sektor"] = sk.get("sektor", "")
            yeni["sanayi"] = sk.get("sanayi", "")
        if not yeni.get("bolunmeler") and mevcut.get("bolunmeler"):
            yeni["bolunmeler"] = mevcut["bolunmeler"]
        veri[kod] = yeni
        korunan += 1
    log("Onceki kayitlari korunan hisse sayisi:", korunan)
    return korunan


# ----------------------------------------------------------------------
# DEĞİŞİKLİK RAPORU
# ----------------------------------------------------------------------
def gecmis_coz(metin):
    sonuc = []
    for parca in str(metin or "").split(","):
        if ":" not in parca:
            continue
        a, b = parca.split(":", 1)
        try:
            sonuc.append((int(a), round(float(b), 6)))
        except ValueError:
            continue
    return sonuc


def cift_farki(eski, yeni):
    e = defaultdict(list)
    y = defaultdict(list)
    for t, v in eski:
        e[t].append(v)
    for t, v in yeni:
        y[t].append(v)
    yeni_l, duz, sil = [], [], []
    for t in sorted(set(e) | set(y)):
        kalan_y = list(y.get(t, []))
        eksik_e = []
        for v in e.get(t, []):
            if v in kalan_y:
                kalan_y.remove(v)
            else:
                eksik_e.append(v)
        n = min(len(eksik_e), len(kalan_y))
        for i in range(n):
            duz.append((t, eksik_e[i], kalan_y[i]))
        for v in kalan_y[n:]:
            yeni_l.append((t, v))
        for v in eksik_e[n:]:
            sil.append((t, v))
    return yeni_l, duz, sil


def degisiklik_raporu(eski, yeni):
    if not eski or not isinstance(eski, dict):
        return {"karsilastirma_yok": True}

    if not any(isinstance(v, dict) and "temettuler" in v for v in eski.values()):
        log("Onceki veri eski formatta (temettuler alani yok), karsilastirma atlandi.")
        return {"karsilastirma_yok": True, "eski_format": True}

    r = {
        "yeni_hisse": [],
        "cikan_hisse": [],
        "yeni_temettu": [],
        "duzeltilen_temettu": [],
        "silinen_temettu": [],
        "yeni_bolunme": [],
        "duzeltilen_bolunme": [],
        "silinen_bolunme": [],
        "sektor": [],
        "fiyat_guncellenen": 0,
        "hisse_sayisi_eski": len(eski),
        "hisse_sayisi_yeni": len(yeni),
    }

    for kod in sorted(set(eski) | set(yeni)):
        e = eski.get(kod)
        y = yeni.get(kod)
        if e is None:
            r["yeni_hisse"].append(kod)
            continue
        if y is None:
            r["cikan_hisse"].append(kod)
            continue
        if not isinstance(e, dict) or not isinstance(y, dict):
            continue

        try:
            fe, fy = float(e.get("fiyat") or 0), float(y.get("fiyat") or 0)
        except (TypeError, ValueError):
            fe, fy = 0.0, 0.0
        if fe > 0 and fy > 0 and abs(fe - fy) > 1e-9:
            r["fiyat_guncellenen"] += 1

        if "temettuler" in e:
            yeni_l, duz, sil = cift_farki(gecmis_coz(e.get("temettuler")), gecmis_coz(y.get("temettuler")))
            for t, v in yeni_l:
                r["yeni_temettu"].append([kod, t, v])
            for t, ev, yv in duz:
                r["duzeltilen_temettu"].append([kod, t, ev, yv])
            for t, v in sil:
                r["silinen_temettu"].append([kod, t, v])

        if "bolunmeler" in e:
            yeni_l, duz, sil = cift_farki(gecmis_coz(e.get("bolunmeler")), gecmis_coz(y.get("bolunmeler")))
            for t, v in yeni_l:
                r["yeni_bolunme"].append([kod, t, v])
            for t, ev, yv in duz:
                r["duzeltilen_bolunme"].append([kod, t, ev, yv])
            for t, v in sil:
                r["silinen_bolunme"].append([kod, t, v])

        es, ei = str(e.get("sektor") or ""), str(e.get("sanayi") or "")
        ys, yi = str(y.get("sektor") or ""), str(y.get("sanayi") or "")
        if ys and es and (es != ys or ei != yi):
            r["sektor"].append([kod, es, ei, ys, yi])

    log("Degisiklik raporu: yeni hisse %d, cikan %d, yeni temettu %d, duzeltilen temettu %d, silinen temettu %d, "
        "yeni bolunme %d, duzeltilen bolunme %d, silinen bolunme %d, sektor %d, fiyati yenilenen %d" % (
            len(r["yeni_hisse"]), len(r["cikan_hisse"]), len(r["yeni_temettu"]), len(r["duzeltilen_temettu"]),
            len(r["silinen_temettu"]), len(r["yeni_bolunme"]), len(r["duzeltilen_bolunme"]),
            len(r["silinen_bolunme"]), len(r["sektor"]), r["fiyat_guncellenen"]))
    return r


def guncelleme_bilgisi(ham, veri, degisiklikler=None, onceki="", eksik=None):
    son_t = 0
    for kayitlar in ham.values():
        for (t_int, _hb) in kayitlar.keys():
            if t_int > son_t:
                son_t = t_int
    son_metin = ""
    if son_t > 0:
        son_metin = "%02d.%02d.%04d" % (son_t % 100, (son_t // 100) % 100, son_t // 10000)
    bilgi = {
        "is_yatirim_guncelleme": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "hisse_sayisi": len(veri),
        "son_temettu_kaydi": son_metin,
        "eksik_hisse_sayisi": len(eksik or []),
    }
    if eksik:
        bilgi["eksik_hisseler"] = sorted(eksik)[:100]
    if onceki:
        bilgi["onceki_guncelleme"] = onceki
    if degisiklikler is not None:
        bilgi["degisiklikler"] = degisiklikler
    return bilgi


def github_dan_oku(dosya):
    if not GITHUB_TOKEN:
        return None
    url = "https://api.github.com/repos/%s/contents/%s" % (REPO, dosya)
    h = {"Authorization": "Bearer " + GITHUB_TOKEN, "Accept": "application/vnd.github.raw+json"}
    for deneme in range(2):
        try:
            r = requests.get(url, headers=h, timeout=60)
            if r.status_code == 404:
                return {}
            if r.status_code != 200:
                log("GitHub eski dosya okuma HTTP %d (%s): %s" % (r.status_code, dosya, r.text[:200]))
                time.sleep(2)
                continue
            d = r.json()
            return d if isinstance(d, dict) else None
        except Exception as e:
            log("GitHub eski dosya okunamadi (%s):" % dosya, repr(e))
            time.sleep(2)
    return None


def github_a_yaz(veri, dosya=DOSYA, mesaj=None):
    if not GITHUB_TOKEN:
        log("GH_TOKEN yok, GitHub'a yazilamadi.")
        return False

    url = "https://api.github.com/repos/%s/contents/%s" % (REPO, dosya)
    h = {"Authorization": "Bearer " + GITHUB_TOKEN, "Accept": "application/vnd.github+json"}

    icerik = json.dumps(veri, indent=2, ensure_ascii=False, sort_keys=True)
    b64 = base64.b64encode(icerik.encode("utf-8")).decode("utf-8")
    mesaj = mesaj or ("otomatik guncelleme: %d hisse temettu verisi" % len(veri))

    for deneme in range(3):
        try:
            sha = ""
            g = requests.get(url, headers=h, timeout=30)
            if g.status_code == 200:
                sha = g.json().get("sha", "")
            elif g.status_code != 404:
                log("GitHub dosya okuma HTTP %d: %s" % (g.status_code, g.text[:300]))

            govde = {"message": mesaj, "content": b64}
            if sha:
                govde["sha"] = sha

            p = requests.put(url, headers=h, json=govde, timeout=60)
            if p.status_code in (200, 201):
                return True
            log("GitHub yazma HTTP %d (deneme %d): %s" % (p.status_code, deneme + 1, p.text[:500]))
        except Exception as e:
            log("GitHub yazma hatasi (deneme %d):" % (deneme + 1), repr(e))
        time.sleep(3)
    return False


def veri_taze_mi(eski_gunc):
    """guncelleme.json'daki zaman ESKI_GUN_ESIGI günden yeni mi ve önceki çalışma eksiksiz mi?"""
    if not isinstance(eski_gunc, dict):
        return False
    z = str(eski_gunc.get("is_yatirim_guncelleme") or "")
    try:
        ep = calendar.timegm(time.strptime(z, "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return False
    yas_gun = (time.time() - ep) / 86400.0
    eksik_sayisi = int(eski_gunc.get("eksik_hisse_sayisi") or 0)
    log("Mevcut verinin yasi: %.1f gun (esik %d gun) | onceki eksik hisse: %d" %
        (yas_gun, ESKI_GUN_ESIGI, eksik_sayisi))
    return yas_gun < ESKI_GUN_ESIGI and eksik_sayisi <= 15


def main():
    sert_sinir_basla()
    eskiyse = "--eskiyse" in sys.argv[1:]

    # 0. Yedek zamanlama modu: veri taze ve eksiksizse hiçbir şey yapmadan çık
    eski_gunc = github_dan_oku(GUNCELLEME_DOSYA)
    if eskiyse and veri_taze_mi(eski_gunc):
        log("Veri taze, yedek calistirma atlandi.")
        return

    session = requests.Session()

    # 1. Kaynaklardan mevcut hisse kodlarını topla
    fiyatlar = fiyatlari_cek(session)
    gas, gas_bol = gas_verisi(session)
    sektorler = sektorleri_cek(session)
    log("Kaynaklar toplandi [%s]" % gecen())

    # Temettü Analiz (gas) listesindeki hisseler ÖNCE sorgulanır
    hedef_kodlar = sorted(set(fiyatlar.keys()) | gas, key=lambda k: (k not in gas, k))
    log("Hedef hisse sayisi:", len(hedef_kodlar))

    # 2. Önceki veriyi oku (kısmi hatada korumak ve değişiklik raporu için)
    eski_veri = github_dan_oku(DOSYA)
    onceki_zaman = ""
    if isinstance(eski_gunc, dict):
        onceki_zaman = str(eski_gunc.get("is_yatirim_guncelleme") or "")

    # 3. İş Yatırım'dan süre bütçeli sorgu
    satirlar, basarisiz = is_yatirim_satirlari(hedef_kodlar)
    if not satirlar:
        log("HATA: Is Yatirim'dan gecerli satir alinamadi.")
        sys.exit(1)

    # Öncelikli (Temettü Analiz / gas) hisselerdeki başarısızlık oranını denetle
    gas_hedef = [k for k in hedef_kodlar if k in gas]
    if gas_hedef:
        gas_basarisiz = sum(1 for k in gas_hedef if k in basarisiz)
        gas_oran = gas_basarisiz / float(len(gas_hedef))
        if gas_oran > MAKS_GAS_HATA_ORANI:
            log("HATA: Temettu Analiz hisselerinin %%%d'i (%d/%d) cekilemedi; veri guncel damgalanmadan cikiliyor." %
                (int(gas_oran * 100), gas_basarisiz, len(gas_hedef)))
            sys.exit(2)
    else:
        genel_oran = len(basarisiz) / float(max(1, len(hedef_kodlar)))
        if genel_oran > MAKS_GAS_HATA_ORANI:
            log("HATA: hisselerin %%%d'i cekilemedi; veri guncel damgalanmadan cikiliyor." %
                int(genel_oran * 100))
            sys.exit(2)

    # 4. Verileri ayrıştır
    ham = temettu_kayitlari(satirlar)
    isy_bol = bolunme_kayitlari(satirlar)
    bolunmeler = bolunmeleri_birlestir(isy_bol, gas_bol)

    # 5. Eksik fiyatları telafi et ve son JSON'u hazırla
    eksik_fiyatlari_tamamla(hedef_kodlar, fiyatlar, gas)
    veri = veriyi_hazirla(ham, fiyatlar, gas, sektorler, bolunmeler)

    # 6. Çekilemeyen hisselerin önceki kayıtlarını koru
    eski_kayitlari_koru(veri, eski_veri, ham, basarisiz, hedef_kodlar, fiyatlar, sektorler)

    log("Hazirlanan hisse sayisi:", len(veri))
    for ornek in ("FROTO", "ISMEN", "AKSA", "TUPRS"):
        if ornek in veri:
            log("  %s bolunmeler: %s" % (ornek, veri[ornek].get("bolunmeler") or "yok"))

    if not veri:
        log("HATA: Hic temettu verisi uretilemedi.")
        sys.exit(1)

    # 7. Değişiklik raporu
    try:
        if eski_veri is None:
            degisiklikler = {"karsilastirma_yok": True}
            log("Onceki veri okunamadi, karsilastirma yapilmadi.")
        else:
            degisiklikler = degisiklik_raporu(eski_veri, veri)
    except Exception as e:
        log("UYARI: degisiklik raporu uretilemedi:", repr(e))
        degisiklikler = {"karsilastirma_yok": True}

    if not github_a_yaz(veri):
        sys.exit(1)

    # 8. Son güncelleme zamanını ve değişiklik raporunu ayrı küçük dosyaya yaz
    if not github_a_yaz(guncelleme_bilgisi(ham, veri, degisiklikler, onceki_zaman, list(basarisiz.keys())),
                        GUNCELLEME_DOSYA, "otomatik guncelleme: is yatirim veri zamani ve degisiklik raporu"):
        log("UYARI: guncelleme.json yazilamadi (ana veri yazildi).")

    log("Tamamlandi [%s]" % gecen())


if __name__ == "__main__":
    main()

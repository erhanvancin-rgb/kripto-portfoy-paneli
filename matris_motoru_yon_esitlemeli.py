"""
Matris puanlama motoru: panel (panel_v2.py) ve GitHub motoru (check_engine.py) AYNI hesabı kullanır.

Süre      | Ağırlık | Mum aralığı | Puanlanan mum sayısı
8 Saat    |  10%    | 15 dakika   | 32
4 Saat    |  15%    |  5 dakika   | 48
2 Saat    |  20%    |  5 dakika   | 24
1 Saat    |  25%    |  5 dakika   | 12
30 Dakika |  30%    |  3 dakika   | 10

LONG ve SHORT puanları BAĞIMSIZDIR: her yön yalnızca kendi lehine olan kanıtla puanlanır, aleyhine olan kanıt
ayrı bir ceza katsayısıyla düşülür (L + S = 100 olmak zorunda değildir). Belirsiz piyasada iki yön de ~50 kalır.
Düzeltme ile gerçek dönüş ayrıştırılır (bkz. pencere_analiz: "devam" / "duzeltme" / "donus").

ISINMA: EMA (7/14/21), RSI ve ATR yalnızca pencerenin kendi mumlarıyla hesaplanırsa oturmaz (ör. 30 mumda EMA50 anlamsızdır).
Bu yüzden her aralıkta puanlanan mumların ÖNCESİNDE ISITMA_MUM kadar ek geçmiş mum çekilir; EMA/RSI/ATR bu uzun seriyle
hesaplanır, gövde/fibonacci/mıknatıs/verimlilik ise yalnızca son N (puanlanan) mumdan çıkarılır.

TOTAL (Top 5) puanı BTC mumlarıyla değil, 5 coinin piyasa değeri ağırlıklı endeksiyle (Σ arz × fiyat) hesaplanır.

Her süre penceresi için 6 kanıt üretilir (her biri -1 = Short ... +1 = Long):
  1) Mum gövdesi baskınlığı      (yeşil/kırmızı gövde büyüklükleri)
  2) EMA etkisi                   (fiyatın EMA20'ye konumu, EMA20 eğimi, EMA9/20/50 dizilimi)
  3) RSI etkisi                   (seviye + ivme, aşırı bölgede yorgunluk cezası)
  4) Fibonacci olası yön          (son bacak yönü + geri çekilme derinliği: sığ geri çekilme = devam)
  5) Fiyatın manyetik çekimi      (fibonacci seviyeleri + EMA20/50 mıknatıs; yakın olan daha çok çeker)
  6) Trend verimliliği            (net yer değiştirme / toplam yol: düz gidişat güçlü, testere gibi hareket zayıf trenddir)

Karar yapısı (her pencere):
  ANA YÖN   = gövde baskınlığı + trend verimliliği (net hareketin yönü)
  TEYİTÇİ   = EMA, RSI, Fibonacci yönü, manyetik çekim: ana yönü destekliyorsa puan güçlenir (çarpan en çok 1,5),
              çelişiyorsa zayıflar (çarpan en az 0,35)
  KAPI      = trend verimliliği düşükse (testere / yatay) puan 50'ye çekilir
Çoklu süre teyidi: baskın yönü destekleyen sürelerin ağırlık toplamı büyükse tüm pencereler güçlenir.
"""
import time
import numpy as np
import pandas as pd

# ------------------------------------------------------------------ AYARLAR (YENİ İNTRADAY SWING KURGUSU)
DILIMLER = [
    # Kullanıcının belirlediği ağırlıklar (10 / 15 / 20 / 25 / 30): toplam %100.
    # Kısa pencereler (30dk + 1s = %55) işlem ufkunu yansıtır; 2s/4s/8s (%45) büyük resmi ve freni sağlar.
    # Kısa pencerelerin gürültüsü yön histerezisi (yon_sec) ile sönümlenir.
    ("8 Saat", "15m", 32, 10.0),
    ("4 Saat", "5m", 48, 15.0),
    ("2 Saat", "5m", 24, 20.0),
    ("1 Saat", "5m", 12, 25.0),
    ("30 Dakika", "3m", 10, 30.0),
]
# EMA50'nin ~%98 oturması için puanlanan mumların öncesine eklenen geçmiş mum sayısı (EMA/RSI/ATR için)
ISITMA_MUM = 100

# Top 5 piyasa değeri endeksi için dolaşımdaki arz (Σ arz × fiyat = Top 5 toplam piyasa değeri)
TOP5_ARZ = {
    "BTC/USDT": 19_700_000,
    "ETH/USDT": 120_000_000,
    "BNB/USDT": 145_000_000,
    "SOL/USDT": 470_000_000,
    "XRP/USDT": 5_700_000_000,
}

# ANA YÖN: net hareketin yönünü belirleyen kanıtlar (gövde baskınlığı + trend verimliliği)
ANA_AGIRLIK = {"govde": 0.6, "trend": 0.4}
# TEYİTÇİLER: Vur-kaç mantığına göre momentum odaklı esnetilmiş ağırlıklar
TEYITCI_AGIRLIK = {"ema": 0.32, "rsi": 0.32, "oncu": 0.16, "fib": 0.10, "mik": 0.10}

TEYIT_K = 1.2                 # teyit çarpanı = 1 + K x (teyitçilerin ana yönle uyumu, -1..+1)
TEYIT_MIN, TEYIT_MAX = 0.35, 1.5
VERIMLILIK_TAM = 0.35         # bu verimlilikte trend kanıtı tam güce ulaşır (Kaufman verimlilik oranı)
VERIMLILIK_KAPI = 0.40        # bu verimlilikten düşük (testere) pencerelerde puan 50'ye çekilir
KAPI_TABAN = 0.30             # verimlilik sıfırken puan çarpanı

AKTIF_KANIT_ESIGI = 0.15      # bir teyitçinin "oy kullanmış" sayılması için asgari güç
KESINLIK = 0.5                # tanh dikliği: büyüdükçe puan 50'den daha hızlı uzaklaşır
MTF_TABAN, MTF_ARTIS = 0.75, 0.50   # çoklu süre çarpanı = 0,75 + 0,50 x uyum (uyum 0..1)

EMA_KONUM_OLCEK = 1.5         # (fiyat - EMA20) / ATR bu değerde tanh ~0,76
EMA_EGIM_OLCEK = 3.0          # EMA20'nin k mumdaki değişimi / ATR
RSI_SEVIYE_OLCEK = 20.0
RSI_IVME_OLCEK = 12.0
MIKNATIS_OLCEK = 0.6

# Geri çekilme derinliği -> devam gücü
FIB_DEVAM = [(0.0, 1.0), (0.236, 1.0), (0.382, 0.8), (0.5, 0.5), (0.618, 0.2), (0.786, -0.3), (1.0, -0.8)]
FIB_SEVIYELER = (0.236, 0.382, 0.5, 0.618, 0.786)
MIKNATIS_KUTLE = {"hi": 0.7, "lo": 0.7, 0.236: 0.6, 0.382: 0.8, 0.5: 1.0, 0.618: 1.0, 0.786: 0.6, "ema20": 1.0, "ema50": 0.8}


# Bağımsız LONG/SHORT için: karşı yön kanıtının cezası (1,0 olsaydı eski "tamamlayıcı" davranışa dönerdi)
CELISKI_CEZA = 0.80
# Düzeltme / gerçek dönüş ayrımı
SINIF_MIN_VERIMLILIK = 0.10   # bundan düşük verimlilikte pencerede ana trend yok sayılır (sınıflama yapılmaz)
DONUS_PAY = 0.35              # gerçek dönüşte gövde kanıtına karışan dönüş payı
DUZELTME_YUMUSATMA = 0.50     # düzeltmede ana trende ters kanıtların en çok bu oranda yumuşatılması
# TREND YÖNÜ TESPİTİ: düzeltme / dönüş kararını SON 1 SAAT ve SON 30 DAKİKANIN EMA + RSI kontrolleri verir
KISA_ETIKETLER = ("1 Saat", "30 Dakika")      # karar pencereleri
KISA_AGIRLIK = {"1 Saat": 0.45, "30 Dakika": 0.55}
TREND_ESIK = 0.10             # ana trendin (uzun pencereler) var sayılması için asgari güç
KARSI_ESIK = 0.20             # bir EMA/RSI kontrolünün "ters yönde" sayılması için asgari güç
DONUS_DERINLIK = 0.382        # gerçek dönüş için ana bacağın geri çekilme alt sınırı
# DÖNÜŞ NOKTASI (rakamsal): son 30 dakikalık hareketin büyüklüğü geçmiş saatlerle kıyaslanır
NOKTA_ESIK = 60.0             # dönüş olasılığı (0-100) bu değeri geçerse VE öncü sinyal teyit ederse yön çevrilir
NOKTA_MIN_YUZDELIK = 0.70     # son 30dk hareketi, geçmiş 30dk hareketlerinin en az %70'inden büyük olmalı
NOKTA_MIN_ATR = 0.8           # ve en az 0,8 (30dk-ATR eşdeğeri) büyüklükte olmalı
NOKTA_AGIRLIK = {"buyukluk": 0.25, "konum": 0.25, "tuketim": 0.15, "yavaslama": 0.15, "onay": 0.20}
NOKTA_PUAN_KAYMA = 14.0       # dönüş noktası kararında en çok (guc x bu kadar) puan eski yönden yeni yöne kaydırılır
NOKTA_MIN_ONAY = 0.20         # EMA/RSI öncü sinyali en az bu kadar dönüş yönünde olmalı (tek başına rakam yetmez)
# Hızlı EMA / RSI tepkisi
RSI_IVME_OLCEK_HIZLI = 8.0    # eskiden 12: RSI ivmesi daha çabuk doyar
ERKEN_ESIK = 0.40             # öncü (erken dönüş) sinyalinin yön tahminine girmesi için asgari net güç (-1..1)
EMA_KESISIM_MUM = 3           # EMA7/EMA14 kesişimi son kaç mumda "taze" sayılır


# ------------------------------------------------------------------ R/R (USDT TABLOSU) SEÇİCİ
# Referans pozisyon 5.000 USDT. Puan -> (RİSK USDT, NET HEDEF USDT). 75 puan merkezdir: 22,50 risk / 32,50 net hedef.
# !! 50 ve 100 satırları GEÇİCİDİR (eski çan eğrisinin şekli 75 noktasına ölçeklenmiştir).
# !! Kesinleşen tablo elinizdeyse yalnızca bu üç satırı (veya satır ekleyerek) değiştirin; başka yere dokunmak gerekmez.
POZISYON_REFERANS_USDT = 5000.0
RISK_HEDEF_TABLOSU_USDT = ((50.0, 18.00, 26.00), (65.0, 20.00, 29.00), (75.0, 22.50, 32.50), (100.0, 16.20, 23.50))
KOMISYON_TAKER_ORAN = 0.0005   # panel_v2.KOMISYON_TAKER ile aynı: giriş + stop çıkışı
KOMISYON_MAKER_ORAN = 0.0002   # panel_v2.KOMISYON_MAKER ile aynı: hedef çıkışı
# True : risk tutarı komisyon DAHİL toplam zarar, net hedef komisyon SONRASI kâr kabul edilir (panelin risk_kapasitesi() mantığı).
# False: tablodaki tutarlar doğrudan fiyat hareketi tutarı sayılır (komisyon ayrıca düşülmez).
RISK_KOMISYON_DAHIL = True

def usdt_to_fiyat_yuzde(risk_usdt, net_hedef_usdt):
    """Tablodaki USDT değerlerini fiyat mesafesine (%) çevirir."""
    poz = POZISYON_REFERANS_USDT
    stop_usdt, hedef_usdt = float(risk_usdt), float(net_hedef_usdt)
    if RISK_KOMISYON_DAHIL:
        stop_usdt -= 2.0 * KOMISYON_TAKER_ORAN * poz                         # stop: taker giriş + taker çıkış
        hedef_usdt += (KOMISYON_TAKER_ORAN + KOMISYON_MAKER_ORAN) * poz       # hedef: taker giriş + maker çıkış
    return max(stop_usdt, 0.0) / poz * 100.0, hedef_usdt / poz * 100.0

def _oran_sec(puan):
    """Puanı 50-100 bandında doğrusal ara değerleyerek (stop %, hedef %) fiyat mesafesi döndürür."""
    p = float(np.clip(float(puan), 50.0, 100.0))
    xs = [x[0] for x in RISK_HEDEF_TABLOSU_USDT]
    risk = float(np.interp(p, xs, [x[1] for x in RISK_HEDEF_TABLOSU_USDT]))
    hedef = float(np.interp(p, xs, [x[2] for x in RISK_HEDEF_TABLOSU_USDT]))
    return usdt_to_fiyat_yuzde(risk, hedef)


# ------------------------------------------------------------------ YARDIMCILAR
def _tanh(x):
    return float(np.tanh(x))


def _kenet(x, alt=-1.0, ust=1.0):
    return float(min(ust, max(alt, x)))


def _atr(df, n=14):
    h, l, c = df["High"].astype(float), df["Low"].astype(float), df["Close"].astype(float)
    onceki = c.shift(1)
    tr = pd.concat([(h - l), (h - onceki).abs(), (l - onceki).abs()], axis=1).max(axis=1)
    atr = float(tr.rolling(n, min_periods=1).mean().iloc[-1])
    if not np.isfinite(atr) or atr <= 0:
        atr = max(float(c.iloc[-1]) * 1e-4, 1e-12)
    return atr


def _rsi(close, n=14):
    delta = close.diff()
    gain = delta.where(delta > 0, 0.0).rolling(window=n, min_periods=n).mean()
    loss = (-delta.where(delta < 0, 0.0)).rolling(window=n, min_periods=n).mean()
    rs = gain / loss.replace(0, np.nan)
    rsi = 100 - (100 / (1 + rs))
    rsi = rsi.where(~((loss == 0) & (gain > 0)), 100.0)
    return rsi


def _parcali(x, noktalar):
    xs, ys = [p[0] for p in noktalar], [p[1] for p in noktalar]
    return float(np.interp(x, xs, ys))


# ------------------------------------------------------------------ ÖNCÜ (ERKEN DÖNÜŞ) SİNYALİ
def _oncu_sinyal(tam, e7, e14, rsi_ser, atr):
    """Henüz fiyata/EMA dizilimine tam yansımamış yön değişimini yakalar. Her yön için 5 kontrol (0..5):
      1) RSI son 3 mumda o yöne ivmeli       2) fiyat/RSI uyumsuzluğu (diverjans) veya RSI'da yükselen dip / alçalan tepe
      3) EMA7 eğimi o yöne döndü             4) EMA7-EMA14 aralığı daralıyor (kesişim yaklaşıyor veya yeni oldu)
      5) fiyat EMA7'yi geri aldı + yükselen dip (SHORT için alçalan tepe)
    Dönüş: (skor -1..+1 = (long_say - short_say)/5, long_say, short_say)."""
    try:
        r = rsi_ser.dropna()
        if len(r) < 10 or len(tam) < 12 or atr <= 0:
            return 0.0, 0, 0
        cl = tam["Close"].astype(float).to_numpy(); lo = tam["Low"].astype(float).to_numpy(); hi = tam["High"].astype(float).to_numpy()
        a7, a14 = e7.to_numpy(), e14.to_numpy()
        rn, r3 = float(r.iloc[-1]), float(r.iloc[-4])
        farklar = np.diff(r.tail(4).to_numpy())
        # diverjans / RSI dip-tepe: son ~24 mum iki yarıya bölünür
        M = min(24, len(tam)); yari = M // 2
        rs_al = rsi_ser.reindex(tam.index).to_numpy()[-M:]
        def _div(d):
            seg_p = (lo if d > 0 else hi)[-M:]
            p1, p2 = seg_p[:yari], seg_p[yari:]
            if len(p1) < 3 or len(p2) < 3 or np.isnan(rs_al).all():
                return False
            i1 = int(np.argmin(p1) if d > 0 else np.argmax(p1)); i2 = int(np.argmin(p2) if d > 0 else np.argmax(p2))
            r1, r2 = rs_al[i1], rs_al[yari + i2]
            if np.isnan(r1) or np.isnan(r2):
                return False
            fiyat_ters = (p2[i2] < p1[i1]) if d > 0 else (p2[i2] > p1[i1])      # fiyat daha düşük dip / daha yüksek tepe
            fiyat_esit = abs(p2[i2] - p1[i1]) <= 0.5 * atr                       # veya yatay
            rsi_iyi = (r2 > r1 + 1.0) if d > 0 else (r2 < r1 - 1.0)              # RSI'da yükselen dip / alçalan tepe
            return bool(rsi_iyi and (fiyat_ters or fiyat_esit))
        gap_now, gap_old = float(a7[-1] - a14[-1]), float(a7[-4] - a14[-4])
        def say(d):
            n = 0
            n += int(d * (rn - r3) >= 3.0 and int((d * farklar > 0).sum()) >= 2)
            n += int(_div(d))
            n += int(d * (a7[-1] - a7[-3]) / atr >= 0.05)
            n += int(d * (gap_now - gap_old) > 0 and (d * gap_now >= 0 or abs(gap_now) <= 0.75 * abs(gap_old)))
            if d > 0:
                n += int(cl[-1] > a7[-1] and lo[-3:].min() > lo[-9:-3].min())
            else:
                n += int(cl[-1] < a7[-1] and hi[-3:].max() < hi[-9:-3].max())
            return n
        nl, ns = say(+1), say(-1)
        return float((nl - ns) / 5.0), int(nl), int(ns)
    except Exception:
        return 0.0, 0, 0


# ------------------------------------------------------------------ PENCERE ANALİZİ
def pencere_analiz(df, n_skor=None):
    nötr = {"govde": 0.0, "ema": 0.0, "rsi": 0.0, "fib": 0.0, "mik": 0.0, "trend": 0.0, "oncu": 0.0}
    gerekli = ("Open", "High", "Low", "Close")
    if df is None or len(df) < 10 or any(c not in df.columns for c in gerekli):
        return {"s": nötr.copy(), "y_adet": 0, "k_adet": 0,
                "detay": {"veri_gecerli": False, "veri_nedeni": "Eksik sütun veya 10'dan az mum"}}
    tam = df.copy().reset_index(drop=True)
    for c in gerekli:
        tam[c] = pd.to_numeric(tam[c], errors="coerce")
    tam = tam.dropna(subset=list(gerekli)).reset_index(drop=True)
    ohlc = tam[list(gerekli)].to_numpy(dtype=float)
    mantikli = (tam["High"] >= tam["Low"]) & (tam["High"] >= tam[["Open", "Close"]].max(axis=1)) & (tam["Low"] <= tam[["Open", "Close"]].min(axis=1))
    if len(tam) < 10 or not np.isfinite(ohlc).all() or not bool(mantikli.all()):
        return {"s": nötr.copy(), "y_adet": 0, "k_adet": 0,
                "detay": {"veri_gecerli": False, "veri_nedeni": "Geçerli OHLC mum sayısı yetersiz veya mum değerleri tutarsız"}}
    d = tam.tail(int(n_skor)).reset_index(drop=True) if (n_skor and len(tam) > int(n_skor)) else tam
    if len(d) < 3:
        return {"s": nötr.copy(), "y_adet": 0, "k_adet": 0,
                "detay": {"veri_gecerli": False, "veri_nedeni": "Puanlama penceresi 3 mumdan kısa"}}
    op, hi, lo, cl = (d[c].astype(float) for c in gerekli)
    cl_tam = tam["Close"].astype(float)
    n = len(d)
    fiyat = float(cl.iloc[-1])
    atr = _atr(tam)

    govde = cl - op
    yesil, kirmizi = float(govde[govde > 0].sum()), float(-govde[govde < 0].sum())
    toplam = yesil + kirmizi
    s_govde = ((yesil - kirmizi) / toplam) if toplam > 0 else 0.0

    e7, e14, e21 = (cl_tam.ewm(span=s, adjust=False).mean() for s in (7, 14, 21))
    ema7, ema14, ema21 = float(e7.iloc[-1]), float(e14.iloc[-1]), float(e21.iloc[-1])
    # HIZLI TEPKİ: kısa eğim penceresi, EMA7 konumu/eğimi ve taze EMA7/EMA14 kesişimi puana doğrudan girer.
    k = max(2, min(4, n // 6))
    s_konum = 0.5 * _tanh(((fiyat - ema7) / atr) / (EMA_KONUM_OLCEK * 0.6)) + 0.5 * _tanh(((fiyat - ema14) / atr) / EMA_KONUM_OLCEK)
    s_egim = (0.5 * _tanh((float(e7.iloc[-1]) - float(e7.iloc[-1 - k])) / atr / EMA_EGIM_OLCEK)
              + 0.5 * _tanh((float(e14.iloc[-1]) - float(e14.iloc[-1 - k])) / atr / EMA_EGIM_OLCEK))
    s_dizilim = 0.6 * np.sign(ema7 - ema14) + 0.4 * np.sign(ema14 - ema21)
    fark = (e7 - e14).tail(EMA_KESISIM_MUM + 1)
    s_kesisim = float(np.sign(fark.iloc[-1])) if (np.sign(fark.iloc[-1]) != np.sign(fark.iloc[0]) and fark.iloc[-1] != 0) else 0.0
    s_ema = 0.25 * s_konum + 0.25 * s_egim + 0.30 * s_dizilim + 0.20 * s_kesisim

    rsi = _rsi(cl_tam)
    rsi_gecerli = rsi.dropna()
    if len(rsi_gecerli) >= 1:
        rsi_now = float(rsi_gecerli.iloc[-1])
        rsi_prev = float(rsi_gecerli.iloc[-4]) if len(rsi_gecerli) > 3 else float(rsi_gecerli.iloc[0])
    else:
        rsi_now = rsi_prev = 50.0
    s_seviye = _kenet((rsi_now - 50.0) / RSI_SEVIYE_OLCEK)
    s_ivme = _kenet((rsi_now - rsi_prev) / RSI_IVME_OLCEK_HIZLI)
    s_rsi_kesis = (0.5 * float(np.sign(rsi_now - 50.0))) if (rsi_prev - 50.0) * (rsi_now - 50.0) < 0 else 0.0
    asiri = 0.0
    if rsi_now > 80:
        asiri = -0.3 * (rsi_now - 80.0) / 20.0
    elif rsi_now < 20:
        asiri = 0.3 * (20.0 - rsi_now) / 20.0
    s_rsi = _kenet(0.45 * s_seviye + 0.40 * s_ivme + 0.15 * s_rsi_kesis + asiri)

    en_yuksek, en_dusuk = float(hi.max()), float(lo.min())
    aralik = en_yuksek - en_dusuk
    i_hi, i_lo = int(np.argmax(hi.values)), int(np.argmin(lo.values))
    s_fib, geri_cekilme, bacak = 0.0, None, 0
    if aralik > 0 and i_hi != i_lo:
        bacak = 1 if i_lo < i_hi else -1
        geri_cekilme = _kenet(((en_yuksek - fiyat) if bacak == 1 else (fiyat - en_dusuk)) / aralik, 0.0, 1.0)
        olcek = min(1.0, max(0.35, aralik / (atr * 8.0)))
        s_fib = bacak * _parcali(geri_cekilme, FIB_DEVAM) * olcek

    mikn = {"hi": en_yuksek, "lo": en_dusuk, "ema20": ema14, "ema50": ema21}
    if aralik > 0:
        for f in FIB_SEVIYELER:
            mikn[f] = en_dusuk + aralik * f
    toplam_cekim, net_cekim = 0.0, 0.0
    for ad, seviye in mikn.items():
        mesafe = abs(seviye - fiyat) / atr
        if mesafe < 0.15:
            continue
        g = MIKNATIS_KUTLE[ad] / (1.0 + mesafe) ** 2
        toplam_cekim += g
        net_cekim += g * (1.0 if seviye > fiyat else -1.0)
    s_mik = (net_cekim / toplam_cekim) * _tanh(toplam_cekim / MIKNATIS_OLCEK) if toplam_cekim > 0 else 0.0

    yol = float(cl.diff().abs().sum())
    net_hareket = float(cl.iloc[-1] - cl.iloc[0])
    verimlilik = (abs(net_hareket) / yol) if yol > 0 else 0.0
    s_trend = float(np.sign(net_hareket)) * min(1.0, verimlilik / VERIMLILIK_TAM)

    s_oncu, oncu_l, oncu_s = _oncu_sinyal(tam, e7, e14, rsi, atr)

    # DÜZELTME / GERÇEK DÖNÜŞ AYRIMI
    # Ana trend = pencerenin net hareketi (verimlilik yeterliyse). Son bacak ana trende TERS ise 5 teyit sayılır:
    #   1) EMA7/EMA14 dizilimi ters yöne döndü   2) EMA14 eğimi ters yönde   3) fiyat EMA21'in ters tarafında
    #   4) RSI 50'yi ters yönde geçti ve ivmesi ters   5) geri çekilme >= %61,8
    # geri çekilme >= %38,2 iken >=4 teyit (veya 3 teyit + %61,8 derinlik) = "donus": yeni yön hızla yükselir, eski trend sönümlenir.
    # Aksi halde "duzeltme": ana trend korunur, ana trende ters kanıtlar yumuşatılır (düzeltme dönüş sayılmaz).
    sinif, sinif_yon, sinif_guc, teyit_say = "devam", 0, 0.0, 0
    ana_yon = int(np.sign(net_hareket)) if verimlilik >= SINIF_MIN_VERIMLILIK else 0
    L = max(4, n // 4)
    if ana_yon != 0 and n > L + 1 and atr > 0:
        son_hareket = float(cl.iloc[-1] - cl.iloc[-1 - L])
        karsi = -ana_yon
        if son_hareket * karsi > 0:
            sertlik = min(1.0, abs(son_hareket) / max(atr * 1.25, 1e-12))
            derinlik = geri_cekilme if (geri_cekilme is not None and bacak == ana_yon) else 0.0
            teyitler = [
                karsi * (ema7 - ema14) > 0,
                karsi * (float(e14.iloc[-1]) - float(e14.iloc[-1 - k])) > 0,
                karsi * (fiyat - ema21) > 0,
                karsi * (rsi_now - 50.0) > 0 and karsi * (rsi_now - rsi_prev) > 0,
                derinlik >= 0.618,
            ]
            teyit_say = int(sum(bool(t) for t in teyitler))
            # Sığ geri çekilme (<%38,2) hızlı göstergeler dönse bile gerçek dönüş sayılmaz: düzeltmedir.
            if derinlik >= 0.382 and (teyit_say >= 4 or (teyit_say == 3 and derinlik >= 0.618)):
                sinif, sinif_yon = "donus", karsi
                sinif_guc = min(1.0, 0.4 + 0.15 * teyit_say) * max(0.6, sertlik)
            else:
                sinif, sinif_yon = "duzeltme", ana_yon
                sinif_guc = sertlik * (1.0 - teyit_say / 5.0)
    s_ham = {"govde": s_govde, "ema": s_ema, "rsi": s_rsi, "fib": s_fib, "mik": s_mik, "trend": s_trend, "oncu": s_oncu}
    if sinif == "donus":
        v = sinif_yon * sinif_guc
        s_govde = _kenet((1.0 - DONUS_PAY) * s_govde + DONUS_PAY * v)
        s_rsi = _kenet(0.70 * s_rsi + 0.30 * v)
        s_ema = _kenet(0.75 * s_ema + 0.25 * v)
        s_trend = s_trend * (1.0 - 0.6 * sinif_guc)   # eski trend hızla sönümlenir ama silinmez
    elif sinif == "duzeltme":
        yumus = 1.0 - DUZELTME_YUMUSATMA * sinif_guc
        if s_govde * ana_yon < 0: s_govde *= yumus
        if s_ema * ana_yon < 0: s_ema *= yumus
        if s_rsi * ana_yon < 0: s_rsi *= yumus
    return {
        "s": {"govde": s_govde, "ema": s_ema, "rsi": s_rsi, "fib": s_fib, "mik": s_mik, "trend": s_trend, "oncu": s_oncu},
        "s_ham": s_ham,
        "y_adet": int((govde > 0).sum()), "k_adet": int((govde < 0).sum()),
        "detay": {"rsi": rsi_now, "atr": atr, "geri_cekilme": geri_cekilme, "bacak": bacak,
                  "ema7": ema7, "ema14": ema14, "ema21": ema21, "verimlilik": verimlilik,
                  "hareket_sinifi": sinif, "sinif_yon": sinif_yon, "sinif_guc": round(sinif_guc, 3),
                  "donus_teyit": teyit_say, "oncu_long": oncu_l, "oncu_short": oncu_s, "ema_kesisim": s_kesisim,
                  "veri_gecerli": True, "veri_nedeni": None,
                  "mum_sayisi": len(tam), "skorlanan_mum": len(d)},
    }


YEDEK_AGIRLIK = {"ema": 0.38, "rsi": 0.27, "oncu": 0.15, "fib": 0.12, "mik": 0.08}
GUCLU_TEYIT_AGIRLIK = {"ema": 0.40, "rsi": 0.27, "oncu": 0.10, "fib": 0.18, "mik": 0.05}


def _yon_pay(analiz, d, teyit_agirlik):
    """Tek bir yönün (d=+1 LONG, d=-1 SHORT) 0..1 payı: yalnızca o yönün lehine kanıt sayılır,
    aleyhine kanıt CELISKI_CEZA ile ayrıca düşülür. Karşı yönün puanından BAĞIMSIZDIR."""
    s = analiz["s"]
    lehte = lambda k: max(0.0, d * s[k])
    aleyhte = lambda k: max(0.0, -d * s[k])
    ana_l = sum(ANA_AGIRLIK[k] * lehte(k) for k in ANA_AGIRLIK)
    ana_a = sum(ANA_AGIRLIK[k] * aleyhte(k) for k in ANA_AGIRLIK)
    if ana_l + ana_a < 0.05:   # gövde/trend belirsizse teyitçilerden yön çıkar
        ana_l = sum(YEDEK_AGIRLIK[k] * lehte(k) for k in YEDEK_AGIRLIK)
        ana_a = sum(YEDEK_AGIRLIK[k] * aleyhte(k) for k in YEDEK_AGIRLIK)
    t_l = sum(teyit_agirlik[k] * lehte(k) for k in teyit_agirlik)
    t_a = sum(teyit_agirlik[k] * aleyhte(k) for k in teyit_agirlik)
    uyan = sum(1 for k in TEYITCI_AGIRLIK if abs(s[k]) >= AKTIF_KANIT_ESIGI and np.sign(s[k]) == d)
    uyum = uyan / float(len(TEYITCI_AGIRLIK))
    carpan = _kenet(1.0 + TEYIT_K * (t_l - t_a), TEYIT_MIN, TEYIT_MAX)
    verimlilik = analiz.get("detay", {}).get("verimlilik", 0.0)
    kapi = KAPI_TABAN + (1.0 - KAPI_TABAN) * min(1.0, verimlilik / VERIMLILIK_KAPI)
    e = (ana_l * carpan - CELISKI_CEZA * ana_a) * kapi
    return float(0.5 + 0.5 * _tanh(KESINLIK * e)), float(uyum)


def pencere_yon_puanlari(analiz, guclu_trend=False):
    """(pay_long, pay_short, uyum_long, uyum_short): iki yön ayrı ayrı hesaplanır, toplamları 1 olmak zorunda değildir."""
    tw = GUCLU_TEYIT_AGIRLIK if guclu_trend else TEYITCI_AGIRLIK
    pl, ul = _yon_pay(analiz, +1, tw)
    ps, us = _yon_pay(analiz, -1, tw)
    return pl, ps, ul, us


def pencere_pay(analiz, guclu_trend=False):
    """Geriye dönük uyumluluk (eski çağrılar için): (long payı, long uyumu, ana yön gücü)."""
    pl, ps, ul, us = pencere_yon_puanlari(analiz, guclu_trend)
    s = analiz["s"]
    return pl, ul, sum(ANA_AGIRLIK[k] * s[k] for k in ANA_AGIRLIK)


# ------------------------------------------------------------------ DÖNÜŞ NOKTASI ÖLÇÜMÜ (SON 30 DK HAREKETİ x GEÇMİŞ SAATLER)
def _temiz_kapanis(df, gerekli=("Open", "High", "Low", "Close")):
    if df is None or len(df) == 0 or any(c not in df.columns for c in gerekli):
        return None
    d = df.copy().reset_index(drop=True)
    for c in gerekli:
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d = d.dropna(subset=list(gerekli)).reset_index(drop=True)
    return d if len(d) else None


def donus_noktasi_olc(pencereler):
    """Son 30 dakikalık iniş/çıkışı geçmiş saatlerle kıyaslayıp 4 rakamsal ölçü üretir (0..1):
      buyukluk  : hareketin, ~5 saatlik geçmiş 30dk hareketleri içindeki yüzdeliği (olağandışı büyük = aşırı)
      konum     : fiyatın 2 saatlik ve 8 saatlik aralığın hangi ucunda olduğu (iniş sonrası dipte / çıkış sonrası tepede)
      tuketim   : son 30dk'nın son 2 saatlik net hareketin ne kadarını tükettiği (patlama/tükeniş)
      yavaslama : hareketin ikinci yarısının birinciye göre yavaşlaması (veya ters dönmesi)
    Dönüş: dict (yon = son 30dk hareket yönü +1/-1) ya da None. Öncü EMA/RSI teyidi trend_yonu_tespit'te eklenir."""
    try:
        etk = {p_[0]: p_[1] for p_ in pencereler}
        d3 = _temiz_kapanis(etk.get("30 Dakika"))
        if d3 is None or len(d3) < 40:
            return None
        B = 10                                               # 3 dakikalık 10 mum = 30 dakika
        c = d3["Close"].to_numpy(float); hi3 = d3["High"].to_numpy(float); lo3 = d3["Low"].to_numpy(float)
        n3 = len(c)
        def _sapma(i):
            """i. muma kadar son 30dk içindeki en büyük tek yönlü sapma: (işaretli büyüklük, uç fiyat, uç indeksi)."""
            c0 = c[i - B]
            yuk, dus = float(hi3[i - B + 1:i + 1].max() - c0), float(c0 - lo3[i - B + 1:i + 1].min())
            if yuk >= dus:
                return yuk, float(hi3[i - B + 1:i + 1].max()), i - B + 1 + int(np.argmax(hi3[i - B + 1:i + 1]))
            return -dus, float(lo3[i - B + 1:i + 1].min()), i - B + 1 + int(np.argmin(lo3[i - B + 1:i + 1]))
        # Hareket = son 30 dakikadaki uç noktaya kadar olan sapma (dönüş başlamış olsa bile iniş/çıkış kaybolmaz)
        hareket, uc, i_uc = _sapma(n3 - 1)
        yon = int(np.sign(hareket))
        if yon == 0:
            return None
        atr3 = _atr(d3)
        esdeger = max(atr3 * np.sqrt(B), 1e-12)              # 30 dakikalık ATR eşdeğeri
        R = abs(hareket) / esdeger
        gecmis = np.array([abs(_sapma(i)[0]) for i in range(B, n3 - 1)])   # geçmiş saatlerin 30dk sapmaları (~5 saat)
        yuzdelik = float((gecmis <= abs(hareket)).mean()) if len(gecmis) else 0.0
        yuzde = hareket / float(c[-1 - B]) * 100.0
        # konum: 2 saatlik (5dk) ve 8 saatlik (15dk) aralıktaki yer (uç noktanın konumu)
        konumlar = []
        for et, mum in (("2 Saat", 24), ("8 Saat", 32)):
            dd = _temiz_kapanis(etk.get(et))
            if dd is not None and len(dd) >= mum:
                t = dd.tail(mum)
                hi_, lo_ = float(t["High"].max()), float(t["Low"].min())
                if hi_ > lo_:
                    konumlar.append(min(1.0, max(0.0, (uc - lo_) / (hi_ - lo_))))
        if not konumlar:
            hi_, lo_ = float(hi3.max()), float(lo3.min())
            konumlar = [min(1.0, max(0.0, (uc - lo_) / (hi_ - lo_)))] if hi_ > lo_ else [0.5]
        pos = float(np.mean(konumlar))
        # iniş sonrası dip bölgesi (pos<=0,30) / çıkış sonrası tepe bölgesi (pos>=0,70) dönüşe işaret eder
        konum = float(min(1.0, max(0.0, ((0.30 - pos) / 0.30) if yon < 0 else ((pos - 0.70) / 0.30))))
        # tükenme: 30dk sapmasının, son 2 saatlik net harekete (uca kadar) oranı
        tuk = 0.0
        d2 = _temiz_kapanis(etk.get("2 Saat"))
        if d2 is not None and len(d2) > 25:
            c2 = d2["Close"].to_numpy(float)
            net2 = float(uc - c2[-1 - 24])
            if np.sign(net2) == yon and abs(net2) > 0:
                tuk = float(min(1.0, max(0.0, (abs(hareket) / abs(net2) - 0.35) / 0.45)))
        # yavaşlama: uçtan geri dönüş oranı veya mum aralıklarının küçülmesi
        geri = abs(float(c[-1]) - uc) / max(abs(hareket), 1e-12)
        ara = (hi3 - lo3)[-B:]
        hiz_orani = float(ara[B // 2:].mean() / max(ara[:B // 2].mean(), 1e-12))
        yav = float(min(1.0, max(min(1.0, geri / 0.5), min(1.0, max(0.0, 1.0 - hiz_orani)))))
        yeterli = bool(yuzdelik >= NOKTA_MIN_YUZDELIK and R >= NOKTA_MIN_ATR)
        return {"yon": yon, "yuzde": round(yuzde, 3), "atr_kat": round(R, 2), "yuzdelik": round(yuzdelik, 3),
                "konum_pos": round(pos, 3), "tuketim_ham": round(tuk, 3), "yeterli": yeterli,
                "olcu": {"buyukluk": float(min(1.0, max(0.0, (yuzdelik - 0.5) / 0.5))), "konum": konum,
                         "tuketim": tuk, "yavaslama": yav}}
    except Exception:
        return None


# ------------------------------------------------------------------ TREND YÖNÜ TESPİTİ (1 SAAT + 30 DAKİKA EMA/RSI)
def trend_yonu_tespit(analizler, nokta=None):
    """analizler: [(etiket, ağırlık, analiz)]. Ana trend uzun pencerelerden (8s/4s/2s) bulunur;
    düzeltme mi gerçek dönüş mü kararı yalnızca SON 1 SAAT ve SON 30 DAKİKANIN EMA + RSI kontrolleriyle verilir.
    Dönüş: (yeni_analizler, bilgi). 1s/30dk verisi yoksa pencere bazlı eski sınıflama aynen kalır."""
    by = {e: (w, a) for e, w, a in analizler}
    bilgi = {"sinif": "devam", "ana_yon": 0, "kisa_skor": 0.0, "teyit": 0, "guc": 0.0, "kullanildi": False}
    if not all(k in by for k in KISA_ETIKETLER):
        return analizler, bilgi
    ham = lambda a: a.get("s_ham", a["s"])
    uzun = [(w, a) for e, w, a in analizler if e not in KISA_ETIKETLER]
    uw = sum(w for w, _ in uzun)
    if uw <= 0:
        return analizler, bilgi
    ana_skor = sum(w * (ANA_AGIRLIK["govde"] * ham(a)["govde"] + ANA_AGIRLIK["trend"] * ham(a)["trend"]) for w, a in uzun) / uw
    ana_yon = int(np.sign(ana_skor)) if abs(ana_skor) >= TREND_ESIK else 0
    e_ema = {e: ham(by[e][1])["ema"] for e in KISA_ETIKETLER}
    e_rsi = {e: ham(by[e][1])["rsi"] for e in KISA_ETIKETLER}
    kisa_skor = sum(KISA_AGIRLIK[e] * (0.5 * e_ema[e] + 0.5 * e_rsi[e]) for e in KISA_ETIKETLER)
    bilgi.update({"ana_yon": ana_yon, "ana_skor": round(ana_skor, 3), "kisa_skor": round(kisa_skor, 3), "kullanildi": True})
    oncu = {e: ham(by[e][1]).get("oncu", 0.0) for e in KISA_ETIKETLER}
    oncu_komb = sum(KISA_AGIRLIK[e] * oncu[e] for e in KISA_ETIKETLER)
    bilgi["oncu_skor"] = round(oncu_komb, 3)
    karsi = -ana_yon
    sinif, guc, teyit, derinlik = None, 0.0, 0, 0.0
    yeni_yon = karsi
    if ana_yon != 0 and kisa_skor * ana_yon < -0.10:
        teyit = sum(1 for e in KISA_ETIKETLER for v in (e_ema[e], e_rsi[e]) if karsi * v >= KARSI_ESIK)   # 0..4
        # Ana bacağın geri çekilme derinliği (4s, yoksa 2s penceresinden): sığ geri çekilme dönüş değil, düzeltmedir.
        for et in ("4 Saat", "2 Saat"):
            if et in by:
                d_ = by[et][1].get("detay", {})
                if d_.get("geri_cekilme") is not None and d_.get("bacak") == ana_yon:
                    derinlik = float(d_["geri_cekilme"]); break
        if (teyit == 4 and derinlik >= DONUS_DERINLIK) or (teyit == 3 and abs(kisa_skor) >= 0.5 and derinlik >= 0.618):
            sinif, guc = "donus", min(1.0, abs(kisa_skor) * 1.5)
        else:
            sinif, guc = "duzeltme", min(1.0, abs(kisa_skor) * 2.0) * (1.0 - 0.5 * teyit / 4.0)
    # ERKEN DÖNÜŞ (yön tahmini): fiyat/EMA henüz ana trendi gösterse bile 1s ve 30dk öncü sinyalleri
    # (RSI ivmesi/diverjans, EMA7 dönüşü, EMA7-EMA14 yakınsaması, EMA7'yi geri alma) ters yönde birleşiyorsa
    # yeni yön kısmi ağırlıkla öne alınır. Gerçek dönüş (donus) zaten daha güçlü olduğundan onu ezmez.
    if ana_yon != 0 and sinif != "donus" and karsi * oncu_komb >= ERKEN_ESIK and all(karsi * oncu[e] >= 0.2 for e in KISA_ETIKETLER):
        # Sığ geri çekilmeli düzeltme olarak işaretlenmişse (derinlik < %38,2) tahmin ağırlığı düşürülür.
        guc = min(0.7, abs(oncu_komb) * 1.2) * (0.6 if sinif == "duzeltme" else 1.0)
        sinif = "erken_donus"
    # DÖNÜŞ NOKTASI: son 30dk iniş/çıkışının büyüklüğü + konumu + tükenmesi + yavaşlaması + EMA/RSI öncü teyidi (0-100 olasılık)
    if nokta:
        c_yon = -nokta["yon"]                         # olası dönüş yönü (iniş sonrası +1/Long, çıkış sonrası -1/Short)
        onay = float(min(1.0, max(0.0, c_yon * oncu_komb)))
        o = nokta["olcu"]
        olasilik = 100.0 * (NOKTA_AGIRLIK["buyukluk"] * o["buyukluk"] + NOKTA_AGIRLIK["konum"] * o["konum"]
                            + NOKTA_AGIRLIK["tuketim"] * o["tuketim"] + NOKTA_AGIRLIK["yavaslama"] * o["yavaslama"]
                            + NOKTA_AGIRLIK["onay"] * onay) if nokta["yeterli"] else 0.0
        bilgi["nokta"] = {"donus_yonu": "Long" if c_yon > 0 else "Short", "olasilik": round(olasilik, 1), "onay": round(onay, 2),
                          "son30_yuzde": nokta["yuzde"], "son30_atr": nokta["atr_kat"], "yuzdelik": nokta["yuzdelik"],
                          "konum_pos": nokta["konum_pos"], "yeterli": nokta["yeterli"],
                          "olcu": {k_: round(v_, 2) for k_, v_ in o.items()}}
        if sinif != "donus" and olasilik >= NOKTA_ESIK and onay >= NOKTA_MIN_ONAY:
            if c_yon != ana_yon:                      # ana trendin tersine (veya trendsiz) dönüş noktası
                sinif, yeni_yon, guc = "donus_noktasi", c_yon, min(0.85, 0.5 + (olasilik - NOKTA_ESIK) / 80.0)
            else:                                     # ana trend yönünde düzeltmenin bittiği nokta
                sinif, yeni_yon, guc = "duzeltme_bitisi", ana_yon, min(1.0, (olasilik - 50.0) / 50.0)
    if sinif is None:
        return analizler, bilgi          # ana trend yok ya da son 1s/30dk ana trendle uyumlu: devam
    _donus_sinifi = sinif in ("donus", "erken_donus", "donus_noktasi")
    bilgi.update({"sinif": sinif, "teyit": teyit, "guc": round(guc, 3), "derinlik": round(derinlik, 3),
                  "yon": (yeni_yon if _donus_sinifi else ana_yon)})
    if sinif in ("donus", "donus_noktasi"):   # güçlü dönüş kararlarında panel histerezisi beklemeden yönü çevirir
        bilgi["zorla_yon"] = "Long" if yeni_yon > 0 else "Short"
    yeni = []
    for e, w, a in analizler:
        r = dict(ham(a))
        if sinif in ("donus", "donus_noktasi"):
            v = yeni_yon * guc
            r["govde"] = _kenet((1.0 - DONUS_PAY) * r["govde"] + DONUS_PAY * v)
            r["rsi"] = _kenet(0.70 * r["rsi"] + 0.30 * v)
            r["ema"] = _kenet(0.75 * r["ema"] + 0.25 * v)
            r["trend"] = r["trend"] * (1.0 - 0.6 * guc)
        elif sinif == "erken_donus":
            v = yeni_yon * guc
            r["govde"] = _kenet((1.0 - 0.6 * DONUS_PAY) * r["govde"] + 0.6 * DONUS_PAY * v)
            r["rsi"] = _kenet(0.80 * r["rsi"] + 0.20 * v)
            r["ema"] = _kenet(0.85 * r["ema"] + 0.15 * v)
            r["trend"] = r["trend"] * (1.0 - 0.4 * guc)
        else:
            yumus = 1.0 - DUZELTME_YUMUSATMA * guc
            for k_ in ("govde", "ema", "rsi"):
                if r[k_] * ana_yon < 0:
                    r[k_] *= yumus
        a2 = dict(a); a2["s"] = r
        d2 = dict(a.get("detay", {})); d2["hareket_sinifi"] = sinif; d2["sinif_kaynagi"] = "30dk hareket x geçmiş saatler + 1s/30dk EMA-RSI" if sinif in ("donus_noktasi", "duzeltme_bitisi") else "1s+30dk EMA/RSI"
        a2["detay"] = d2
        yeni.append((e, w, a2))
    return yeni, bilgi


# ------------------------------------------------------------------ YÖN SEÇİMİ (YUMUŞATMA + ZAMAN ONAYI + BEKLEME)
# Yön tek bir hesaplamayla değişmez. Karşı yön, YUMUŞATILMIŞ puanlarda en az YON_HISTEREZIS puan öndeyse VE bu üstünlük
# kesintisiz YON_ONAY_SN saniye sürerse VE son yön değişiminden beri YON_BEKLEME_SN geçmişse yön çevrilir.
# İstisna: gerçek dönüş / dönüş noktası kararı (zorla) hem ham puanlar o yönü gösteriyorsa beklemeden çevirir.
YON_HISTEREZIS = 5.0     # karşı yön en az bu kadar puan öne geçmeli
YON_ONAY_SN = 180        # üstünlük en az bu süre kesintisiz sürmeli (yenileme ~1 dk ise ~3 ölçüm)
YON_BEKLEME_SN = 600     # iki yön değişimi arası asgari süre
YON_EMA_ALFA = 0.40      # puan yumuşatma: yeni ölçümün ağırlığı
_YON_DURUM = {}          # {anahtar: {"yon","t_degisim","t_karsi","l","s"}}; süreç yeniden başlayınca sıfırlanır


def yon_sec(anahtar, nihai_long, nihai_short, histerezis=None, zorla=None, simdi=None):
    """(yön, puan) döndürür. puan, seçilen yönün yumuşatılmış puanıdır. anahtar=None ise durumsuz düz karşılaştırma."""
    h = YON_HISTEREZIS if histerezis is None else float(histerezis)
    t = time.time() if simdi is None else float(simdi)
    ham = "Long" if nihai_long >= nihai_short else "Short"
    if anahtar is None:
        return ham, round(float(max(nihai_long, nihai_short)), 2)
    d = _YON_DURUM.get(anahtar)
    if d is None:
        _YON_DURUM[anahtar] = {"yon": ham, "t_degisim": t - YON_BEKLEME_SN, "t_karsi": None,
                               "l": float(nihai_long), "s": float(nihai_short)}
        return ham, round(float(max(nihai_long, nihai_short)), 2)
    a = YON_EMA_ALFA
    d["l"] = a * float(nihai_long) + (1.0 - a) * d["l"]
    d["s"] = a * float(nihai_short) + (1.0 - a) * d["s"]
    mevcut = d["yon"]
    if zorla in ("Long", "Short") and zorla == ham and zorla != mevcut:
        d["yon"], d["t_degisim"], d["t_karsi"] = zorla, t, None      # güçlü dönüş: beklemeden
        d["l"], d["s"] = float(nihai_long), float(nihai_short)       # yumuşatma yeni yöne hizalanır
    else:
        yumus_ham = "Long" if d["l"] >= d["s"] else "Short"
        if yumus_ham != mevcut:
            fark = (d["l"] - d["s"]) if yumus_ham == "Long" else (d["s"] - d["l"])
            if fark >= h:
                if d["t_karsi"] is None:
                    d["t_karsi"] = t
                if (t - d["t_karsi"]) >= YON_ONAY_SN and (t - d["t_degisim"]) >= YON_BEKLEME_SN:
                    d["yon"], d["t_degisim"], d["t_karsi"] = yumus_ham, t, None
            else:
                d["t_karsi"] = None       # üstünlük kesildi: onay sayacı sıfırlanır
        else:
            d["t_karsi"] = None
    yon = d["yon"]
    return yon, round(float(d["l"] if yon == "Long" else d["s"]), 2)


# ------------------------------------------------------------------ MATRİS
def matris_hesapla(pencereler):
    """Verisi geçerli pencereleri ağırlıkları yeniden ölçekleyerek hesaplar; eksik veri nötr oy sayılmaz."""
    analizler = []
    for p_ in pencereler:
        etiket, df, agirlik = p_[0], p_[1], float(p_[2])
        n_skor = p_[3] if len(p_) > 3 else None
        a = pencere_analiz(df, n_skor)
        analizler.append((etiket, agirlik, a))
    # Tüm pencereleri sakla: geçersiz olanlar da teşhis/arayüzde görünmeli.
    analizler_all = analizler[:]
    gecerli = [(e, w, a) for e, w, a in analizler if a.get("detay", {}).get("veri_gecerli", False)]
    toplam_agirlik = sum(w for _, w, _ in gecerli)
    if not gecerli or toplam_agirlik <= 0:
        return {"nihai_long": 0.0, "nihai_short": 0.0, "katkilar": {
            e: {"sl": 0.0, "ss": 0.0, "y_adet": 0, "k_adet": 0, "pay": 0.5, "uyum": 0.0,
                "kanitlar": a["s"], "detay": a["detay"]} for e, _, a in analizler},
            "mtf_uyum": 0.0, "mtf_carpan": MTF_TABAN, "guclu_trend_modu": False,
            "teyit_modu": "Veri yok", "veri_durumu": "veri_yok", "gecerli_pencere": 0,
            "gecersiz_pencere": len(analizler)}

    analizler = [(e, w / toplam_agirlik, a) for e, w, a in gecerli]
    analizler, trend_bilgi = trend_yonu_tespit(analizler, donus_noktasi_olc(pencereler))
    def birlestir(guclu_trend):
        ara = []
        for etiket, w, a in analizler:
            pl, ps, ul, us = pencere_yon_puanlari(a, guclu_trend=guclu_trend)
            ara.append((etiket, w, a, pl, ps, ul, us))
        # Çoklu süre teyidi her yön için AYRI hesaplanır: yönü destekleyen (pay > 0,5) sürelerin ağırlık toplamı.
        uyum_l = sum(w for _, w, _, pl, _, _, _ in ara if pl > 0.5)
        uyum_s = sum(w for _, w, _, _, ps, _, _ in ara if ps > 0.5)
        mtf_l, mtf_s = MTF_TABAN + MTF_ARTIS * uyum_l, MTF_TABAN + MTF_ARTIS * uyum_s
        katkilar, long_toplam, short_toplam = {}, 0.0, 0.0
        for etiket, w, a, pl, ps, ul, us in ara:
            pl2 = _kenet(0.5 + (pl - 0.5) * mtf_l, 0.0, 1.0)
            ps2 = _kenet(0.5 + (ps - 0.5) * mtf_s, 0.0, 1.0)
            sl, ss = 100.0 * w * pl2, 100.0 * w * ps2
            long_toplam += sl; short_toplam += ss
            katkilar[etiket] = {"sl": round(sl, 2), "ss": round(ss, 2), "y_adet": a["y_adet"],
                "k_adet": a["k_adet"], "pay": round(pl2, 4), "pay_short": round(ps2, 4),
                "uyum": round(max(ul, us), 2), "uyum_long": round(ul, 2), "uyum_short": round(us, 2),
                "kanitlar": {k: round(v, 3) for k, v in a["s"].items()}, "detay": a["detay"]}
        # Veri olmayan zaman dilimlerini ekle; ancak toplam puana ağırlık katkısı yapmazlar.
        for etiket, _, a in analizler_all:
            if etiket not in katkilar:
                katkilar[etiket] = {"sl": 0.0, "ss": 0.0, "y_adet": 0, "k_adet": 0,
                    "pay": 0.5, "pay_short": 0.5, "uyum": 0.0, "kanitlar": a["s"], "detay": a["detay"]}
        mtf_uyum = max(uyum_l, uyum_s)
        return {"nihai_long": round(long_toplam, 2), "nihai_short": round(short_toplam, 2),
                "katkilar": katkilar, "mtf_uyum": round(mtf_uyum, 3),
                "mtf_uyum_long": round(uyum_l, 3), "mtf_uyum_short": round(uyum_s, 3),
                "mtf_carpan": round(MTF_TABAN + MTF_ARTIS * mtf_uyum, 3)}
    ilk = birlestir(False)
    guclu_trend = max(ilk["nihai_long"], ilk["nihai_short"]) >= 70.0
    sonuc = birlestir(True) if guclu_trend else ilk
    sonuc["guclu_trend_modu"] = bool(guclu_trend)
    sonuc["teyit_modu"] = "EMA7/14/21 + RSI + Fibonacci ağırlıklı" if guclu_trend else "Standart"
    sonuc["bagimsiz_puanlama"] = True
    sonuc["trend_tespit"] = trend_bilgi
    # Dönüş noktası kararı rakamsal olarak puana yansır: puan eski yönden yeni yöne kayar (yalnızca nihai toplamlar).
    if trend_bilgi.get("sinif") == "donus_noktasi" and trend_bilgi.get("zorla_yon") in ("Long", "Short"):
        kayma = NOKTA_PUAN_KAYMA * float(trend_bilgi.get("guc", 0.0))
        yeni_l, yeni_s = sonuc["nihai_long"], sonuc["nihai_short"]
        if trend_bilgi["zorla_yon"] == "Long":
            yeni_l, yeni_s = min(100.0, yeni_l + kayma), max(0.0, yeni_s - kayma)
        else:
            yeni_l, yeni_s = max(0.0, yeni_l - kayma), min(100.0, yeni_s + kayma)
        sonuc["nihai_long"], sonuc["nihai_short"] = round(yeni_l, 2), round(yeni_s, 2)
        trend_bilgi["puan_kaymasi"] = round(kayma, 2)
    sonuc["veri_durumu"] = "tam" if len(gecerli) == len(pencereler) else "kismi"
    sonuc["gecerli_pencere"] = len(gecerli)
    sonuc["gecersiz_pencere"] = len(pencereler) - len(gecerli)
    return sonuc


# ------------------------------------------------------------------ TOP 5 ENDEKSİ
def birlesik_endeks(coin_dfleri):
    parcalar = []
    for coin, arz in TOP5_ARZ.items():
        df = coin_dfleri.get(coin)
        if df is None or len(df) == 0:
            return pd.DataFrame()
        parcalar.append(df.set_index("timestamp")[["Open", "High", "Low", "Close"]].astype(float) * float(arz))
    ortak = parcalar[0].index
    for p_ in parcalar[1:]:
        ortak = ortak.intersection(p_.index)
    if len(ortak) == 0:
        return pd.DataFrame()
    toplam = parcalar[0].loc[ortak]
    for p_ in parcalar[1:]:
        toplam = toplam + p_.loc[ortak]
    return toplam.reset_index()


# ------------------------------------------------------------------ STOP / HEDEF DOKUNUŞU
def uc_takip(mumlar, long_mi, giris, onceki=None, baslangic_ms=None, bitis_ms=None, simdi_ms=None):
    """İşlem boyunca en yüksek / en düşük fiyatı 1 dakikalık mumların High/Low değerlerinden izler (fitiller dahil).

    onceki: {"ust","ust_ms","alt","alt_ms"} (önceki takipten devam; yoksa giriş fiyatından başlar)
    Yalnızca (baslangic_ms, bitis_ms] aralığında AÇILIŞ zamanı olan mumlar işlenir; bitis_ms=None ise hepsi.
    simdi_ms verilirse oluşmakta olan (kapanmamış) mum uçlara dahil edilir ama son_ms onun ÖNCESİNDE kalır;
    böylece sonraki takip aynı mumu yeniden okur ve dakika içindeki yeni uçları kaçırmaz.
    Dönüş: {"ust","ust_ms","alt","alt_ms","son_ms","mae","mfe","degisti"} (mae/mfe: giriş fiyatına göre %, >= 0)."""
    giris = float(giris)
    o = dict(onceki or {})
    ust = float(o["ust"]) if o.get("ust") not in (None, "") and not pd.isna(o.get("ust")) else giris
    alt = float(o["alt"]) if o.get("alt") not in (None, "") and not pd.isna(o.get("alt")) else giris
    ust_ms = o.get("ust_ms") if o.get("ust_ms") not in (None, "") and not pd.isna(o.get("ust_ms")) else baslangic_ms
    alt_ms = o.get("alt_ms") if o.get("alt_ms") not in (None, "") and not pd.isna(o.get("alt_ms")) else baslangic_ms
    son_ms = baslangic_ms
    degisti = False
    if mumlar is not None and len(mumlar) > 0 and baslangic_ms is not None:
        zs = mumlar["timestamp"]
        if np.issubdtype(zs.dtype, np.number):
            ms = zs.astype("int64").values
        else:
            ms = ((pd.to_datetime(zs, utc=True) - pd.Timestamp("1970-01-01", tz="UTC")) // pd.Timedelta(milliseconds=1)).values.astype("int64")
        hi = mumlar["High"].astype(float).values
        lo = mumlar["Low"].astype(float).values
        sec = ms > int(baslangic_ms)
        if bitis_ms is not None:
            sec &= ms <= int(bitis_ms)
        if sec.any():
            idx = np.where(sec)[0]
            i_ust, i_alt = idx[int(np.argmax(hi[idx]))], idx[int(np.argmin(lo[idx]))]
            if hi[i_ust] > ust:
                ust, ust_ms, degisti = float(hi[i_ust]), int(ms[i_ust]), True
            if lo[i_alt] < alt:
                alt, alt_ms, degisti = float(lo[i_alt]), int(ms[i_alt]), True
            kapali = idx if simdi_ms is None else idx[ms[idx] + 60000 <= int(simdi_ms)]
            if len(kapali):
                son_ms = int(ms[kapali].max())
    if long_mi:
        mae, mfe = (giris - alt) / giris * 100.0, (ust - giris) / giris * 100.0
    else:
        mae, mfe = (ust - giris) / giris * 100.0, (giris - alt) / giris * 100.0
    return {"ust": ust, "ust_ms": ust_ms, "alt": alt, "alt_ms": alt_ms, "son_ms": son_ms,
            "mae": max(0.0, mae), "mfe": max(0.0, mfe), "degisti": degisti}


def dokunus_bul(mumlar, long_mi, stop, hedef, baslangic_utc_ms):
    if mumlar is None or len(mumlar) == 0:
        return None
    zs = mumlar["timestamp"]
    if np.issubdtype(zs.dtype, np.number):
        ms = zs.astype("int64").values
    else:
        ms = ((pd.to_datetime(zs, utc=True) - pd.Timestamp("1970-01-01", tz="UTC")) // pd.Timedelta(milliseconds=1)).values.astype("int64")
    hi = mumlar["High"].astype(float).values
    lo = mumlar["Low"].astype(float).values
    for i in np.argsort(ms):
        if ms[i] <= baslangic_utc_ms:
            continue
        if long_mi:
            stop_vurdu, hedef_vurdu = lo[i] <= stop, hi[i] >= hedef
        else:
            stop_vurdu, hedef_vurdu = hi[i] >= stop, lo[i] <= hedef
        if stop_vurdu:
            return "stop", int(ms[i])
        if hedef_vurdu:
            return "hedef", int(ms[i])
    return None




# ------------------------------------------------------------------ OTOMATIK ISLEM KAPISI + VOLATILITE STOPU
def _zaman_dilimi_yon_analizi(df):
    """Kapanmış mumlarla EMA/RSI/Fibonacci ve yapı yönünü -1..+1 aralığında ölçer."""
    if df is None or len(df) < 35:
        return {"skor": 0.0, "yon": "Nötr", "rsi": 50.0, "gecerli": False}
    d = df.copy()
    for col in ("Open", "High", "Low", "Close"):
        d[col] = pd.to_numeric(d[col], errors="coerce")
    d = d.dropna(subset=["Open", "High", "Low", "Close"])
    if len(d) < 35:
        return {"skor": 0.0, "yon": "Nötr", "rsi": 50.0, "gecerli": False}
    d = d.iloc[:-1]  # oluşmakta olan mum kullanılmaz
    c, h, l = d.Close.astype(float), d.High.astype(float), d.Low.astype(float)
    e7, e14, e21 = (c.ewm(span=n, adjust=False).mean() for n in (7, 14, 21))
    rsi_ser = _rsi(c)
    rsi_now = float(rsi_ser.iloc[-1]) if pd.notna(rsi_ser.iloc[-1]) else 50.0
    rsi_prev = float(rsi_ser.iloc[-4]) if len(rsi_ser) >= 4 and pd.notna(rsi_ser.iloc[-4]) else rsi_now
    atr = _atr(d)
    price = float(c.iloc[-1])
    ema_order = (np.sign(float(e7.iloc[-1]-e14.iloc[-1])) + np.sign(float(e14.iloc[-1]-e21.iloc[-1]))) / 2
    ema_slope = np.tanh((float(e14.iloc[-1])-float(e14.iloc[-5])) / max(atr, 1e-12))
    price_pos = np.tanh((price-float(e21.iloc[-1])) / max(atr, 1e-12))
    rsi_level = np.clip((rsi_now-50.0)/20.0, -1, 1)
    rsi_momentum = np.clip((rsi_now-rsi_prev)/12.0, -1, 1)
    # Son 24 mumun Fibonacci bacağı: düzeltme derinliği, trend yönünü tek başına tersine çevirmez.
    hh, ll = float(h.tail(24).max()), float(l.tail(24).min())
    fib_score = 0.0
    if hh > ll:
        if float(c.iloc[-8]) < float(c.iloc[-1]):
            retrace = (hh-price)/(hh-ll)
            fib_score = 0.5 if retrace <= 0.5 else (-0.35 if retrace >= 0.786 else 0.1)
        elif float(c.iloc[-8]) > float(c.iloc[-1]):
            retrace = (price-ll)/(hh-ll)
            fib_score = -0.5 if retrace <= 0.5 else (0.35 if retrace >= 0.786 else -0.1)
    score = float(np.clip(0.30*ema_order + 0.25*ema_slope + 0.20*price_pos + 0.15*rsi_level + 0.07*rsi_momentum + 0.03*fib_score, -1, 1))
    return {"skor": score, "yon": "Long" if score >= 0.18 else ("Short" if score <= -0.18 else "Nötr"),
            "rsi": rsi_now, "gecerli": True, "fiyat": price, "ema7": float(e7.iloc[-1]),
            "ema14": float(e14.iloc[-1]), "ema21": float(e21.iloc[-1])}


def otomatik_islem_kontrol(df, yon, atr_asiri=2.2, ani_sicrama=2.5, seviye_atr=0.20):
    """2h/1h ana yön, 30m düzeltme/teyit, 5m giriş kalitesi. Zayıf tekil teyitlerle kilitlemez."""
    nedenler, uyarilar = [], []
    if isinstance(df, dict):
        d5 = df.get("5m")
        analizler = {tf: _zaman_dilimi_yon_analizi(df.get(tf)) for tf in ("2h", "1h", "30m")}
    else:  # Eski çağrılar için geriye dönük uyumluluk
        d5 = df
        analizler = {}
    if d5 is None or len(d5) < 60:
        return {"izin": False, "nedenler": ["Yeterli 5 dakikalık mum verisi yok (en az 60 mum gerekli)"], "uyarilar": [], "atr": None}
    d = d5.copy()
    for col in ("Open", "High", "Low", "Close"):
        d[col] = pd.to_numeric(d[col], errors="coerce")
    d = d.dropna(subset=["Open", "High", "Low", "Close"])
    if len(d) < 60:
        return {"izin": False, "nedenler": ["Geçerli 5 dakikalık mum sayısı yetersiz"], "uyarilar": [], "atr": None}
    c, h, l = d.Close, d.High, d.Low
    atr_ser = pd.concat([(h-l), (h-c.shift()).abs(), (l-c.shift()).abs()], axis=1).max(axis=1).rolling(14).mean()
    atr = float(atr_ser.iloc[-2] if len(atr_ser) > 2 else atr_ser.iloc[-1])
    if not np.isfinite(atr) or atr <= 0:
        return {"izin": False, "nedenler": ["ATR hesaplanamadı"], "uyarilar": [], "atr": None}
    son = d.iloc[-2]
    son_aralik = float(son.High-son.Low)
    if son_aralik > ani_sicrama*atr:
        uyarilar.append(f"Ani mum hareketi: {son_aralik/atr:.2f} ATR; yeni mum teyidi beklenmesi daha sağlıklı")
    atr_ref = float(atr_ser.iloc[-52:-2].median()) if len(atr_ser.dropna()) >= 20 else atr
    if atr_ref > 0 and atr/atr_ref > atr_asiri:
        uyarilar.append(f"Volatilite yükseldi: ATR geçmiş medyanın {atr/atr_ref:.2f} katı")

    long = "long" in str(yon).lower()
    sign = 1 if long else -1
    # 2h ve 1h yönü ana karar; 30m sadece giriş zamanlaması/düzeltme teyidi.
    if analizler and all(analizler[x]["gecerli"] for x in ("2h", "1h", "30m")):
        s2, s1, s30 = (analizler[x]["skor"] for x in ("2h", "1h", "30m"))
        ana = 0.55*s2 + 0.45*s1
        ana_uyum = sign*ana
        kisa_uyum = sign*s30
        if ana_uyum < -0.28 and kisa_uyum < -0.18:
            # Ana trendin tersine kısa vadeli düzeltme işlemi ancak 30m henüz
            # aşırı güçlü değilken ve 5m'de gerçek dönüş işaretleri birlikteyse açılabilir.
            # Böylece 2h/1h trendi LONG diye her SHORT fırsatı kilitlenmez;
            # fakat yalnızca matris puanına bakarak da ters işlem açılmaz.
            c5 = c.astype(float)
            e7s = c5.ewm(span=7, adjust=False).mean()
            e14s = c5.ewm(span=14, adjust=False).mean()
            r5 = _rsi(c5)
            px5 = float(c5.iloc[-2])
            e7v, e14v = float(e7s.iloc[-2]), float(e14s.iloc[-2])
            r_now = float(r5.iloc[-2]) if pd.notna(r5.iloc[-2]) else 50.0
            r_old = float(r5.iloc[-5]) if len(r5) >= 5 and pd.notna(r5.iloc[-5]) else r_now
            # Kapanmış 5m mumları üzerinden bağımsız dönüş kanıtları.
            kisa_isaretler = [
                px5 < e7v,
                e7v < e14v or float(e7s.iloc[-2] - e7s.iloc[-5]) < 0,
                r_now < 50.0 and r_now < r_old,
                px5 < float(c5.iloc[-5]),
            ]
            kisa_teyit_sayisi = sum(bool(x) for x in kisa_isaretler)
            duzeltme_islemi_uygun = abs(s30) <= 0.30 and kisa_teyit_sayisi >= 3
            if duzeltme_islemi_uygun:
                uyarilar.append(
                    f"SHORT düzeltme fırsatı: 2s/1s ana trend LONG olsa da 30m zayıflaması ve "
                    f"5m dönüş teyidi {kisa_teyit_sayisi}/4 destekliyor; karşı-trend işlem, "
                    "hedef yakın destekle sınırlı tutulmalı"
                )
            else:
                # Yön panelde (matris puanıyla) kesinleşir; bu ikinci filtre yönü ENGELLEMEZ, yalnızca uyarır.
                uyarilar.append(
                    f"Seçilen yön ana trendin tersinde (2s {s2:+.2f}, 1s {s1:+.2f}, 30d {s30:+.2f}); "
                    f"5m dönüş teyidi {kisa_teyit_sayisi}/4 — karşı-trend işlem, hedef yakın seviyeyle sınırlı tutulmalı"
                )
        elif ana_uyum < -0.12:
            uyarilar.append(f"Ana trend seçilen yönü henüz desteklemiyor (2s {s2:+.2f}, 1s {s1:+.2f}); bu işlem karşı-trend niteliğinde")
        elif ana_uyum > 0.22 and kisa_uyum < -0.20:
            uyarilar.append("30 dakikalık dilimde ana trende karşı düzeltme var; stopu büyütmek yerine düzeltmenin bitiş teyidi beklenmeli")
        elif ana_uyum > 0.22 and kisa_uyum > 0.10:
            uyarilar.append("2 saat ve 1 saat ana trendi, 30 dakika giriş yönünü destekliyor")
        else:
            uyarilar.append("Zaman dilimleri karışık; yön puanı ve fiyat teyidi birlikte izlenmeli")
    else:
        uyarilar.append("Üst zaman dilimi verisi eksik; yön değerlendirmesi 5 dakikalık veriye dayanıyor")
        # Geriye dönük çağrı: çok katı 2/3 kapısı yerine yalnızca sert ters yönü engelle.
        e7, e14, e21 = (float(c.ewm(span=n, adjust=False).mean().iloc[-2]) for n in (7,14,21))
        ters_ema = (e7 < e14 < e21) if long else (e7 > e14 > e21)
        rsi_s = _rsi(c)
        rv = float(rsi_s.iloc[-2]) if pd.notna(rsi_s.iloc[-2]) else 50.0
        ters_momentum = (float(c.iloc[-2]) < float(c.iloc[-8]) and rv < 45) if long else (float(c.iloc[-2]) > float(c.iloc[-8]) and rv > 55)
        if ters_ema and ters_momentum:
            uyarilar.append("5 dakikalık EMA yapısı ve momentum seçilen yönün tersinde (yalnızca uyarı; yön engellenmez)")

    # Yakın karşı swing: yalnızca hedef alanını gerçekten daraltıyorsa uyarı; tek başına kilitleme yok.
    hi, lo, fiyat = float(h.iloc[-22:-2].max()), float(l.iloc[-22:-2].min()), float(c.iloc[-2])
    if hi > lo:
        karsi_seviye = (hi-fiyat)/atr if long else (fiyat-lo)/atr
        if karsi_seviye < 0.55:
            uyarilar.append("Yakın direnç/destek var; kâr hedefi bu seviyenin ötesine taşınmamalı")
    return {"izin": not nedenler, "nedenler": nedenler, "uyarilar": uyarilar, "atr": atr,
            "fiyat": fiyat, "zaman_dilimleri": analizler}


# True : yakın yerel tepe/dip hedefi o seviyenin %90'ına çeker, ANCAK hedef hiçbir zaman stop mesafesinin
#        MIN_HEDEF_STOP_KATI katının altına düşmez (ve tablo hedefini de aşmaz).
# False: hedef puan tablosundaki değerde kalır, direnç/destek hedefi hiç kısaltmaz.
HEDEF_DIRENC_KISALTMA = True
# --- HEDEF HER ZAMAN RİSKİN ÜSTÜNDE: net hedef / toplam risk (komisyon dahil) en az RR_MIN_NET olur.
# İşlem verisi (83 işlem): stop ATR/pivot ile tablonun ortalama 1,6 katına (3,4 katına kadar) genişliyor, hedef
# tabloda sabit kalıyordu; 49 işlemde net hedef riskin altındaydı. Artık stop bir bantta tutulur, hedef riskten türetilir.
RR_MIN_NET = 1.25      # net hedef >= 1,25 x risk
STOP_MIN_PCT = 0.32    # bundan dar stop piyasa gürültüsüne takılıyor (veride <%0,30 stoplarda kazanma %25)
STOP_MAX_PCT = 0.55    # tavan; ATR daha genişse stop burada tutulur, hedef riskle birlikte büyür
MIN_HEDEF_STOP_KATI = 1.5   # (eski) artık kullanılmıyor; alt sınır RR_MIN_NET'ten gelir

def volatilite_stop_hedef(df, yon, giris, puan, atr_katsayi=1.6):
    """Yakın piyasa yapısı + ATR ile stop; hedefi yakın karşı seviyeye göre sınırlar.

    Dönüş: (stop, hedef, atr, stop_mesafe_pct, hata_mesaji).
    Uzak 20-mum ekstremi stopu gereksiz büyütmek için kullanılmaz.
    """
    stop_pct, hedef_pct = _oran_sec(puan)
    if df is None or len(df) < 30 or not giris or float(giris) <= 0:
        return (None, None, None, None, "Stop/hedef için en az 30 geçerli mum ve pozitif giriş fiyatı gerekli.")
    d = df.copy()
    for col in ("Open", "High", "Low", "Close"):
        d[col] = pd.to_numeric(d[col], errors="coerce")
    d = d.dropna(subset=["Open", "High", "Low", "Close"])
    if len(d) < 30:
        return (None, None, None, None, "Stop/hedef için geçerli mum sayısı yetersiz.")
    d = d.iloc[:-1]  # kapanmamış mum hariç
    atr = _atr(d)
    long = "long" in str(yon).lower()
    giris = float(giris)
    atr_pct = atr/giris*100.0
    # 5m grafikte son 8 kapanmış mum içindeki yakın pivot; uzak 20-mum ekstremi kullanılmaz.
    recent = d.tail(8)
    swing_low = float(recent["Low"].min())
    swing_high = float(recent["High"].max())
    tampon = 0.10*atr
    # Skor tabanı ile 1.0 ATR koruma mesafesi karşılaştırılır; 1.6 ATR'lik genişletme yok.
    taban_mesafe = max(stop_pct, atr_pct*max(0.8, min(float(atr_katsayi), 1.0)))
    if long:
        pivot_stop = swing_low-tampon
        pivot_mesafe = (giris-pivot_stop)/giris*100.0
        # Pivot girişten çok uzaktaysa stopu oraya kadar genişletme; ATR/puan tabanını kullan.
        yuzde_stop = max(taban_mesafe, pivot_mesafe) if 0 < pivot_mesafe <= max(1.25*taban_mesafe, atr_pct*1.35) else taban_mesafe
        stop = giris*(1-yuzde_stop/100.0)
        hedef = giris*(1+hedef_pct/100.0)
        # Yakın direnç hedefin önündeyse hedefi direnç öncesine al.
        # Yalnızca anlamlı uzaklıktaki yerel tepe direnç kabul edilir; anlık fitiller hedefi sıfırlamaz.
        h_ser = d["High"].astype(float).tail(30).reset_index(drop=True)
        tepe_mask = (h_ser >= h_ser.shift(1)) & (h_ser >= h_ser.shift(-1))
        direncler = h_ser[tepe_mask & (h_ser > giris + 0.35*atr)]
        if not direncler.empty:
            yakin_direnc = float(direncler.min())
            alan = (yakin_direnc-giris)/giris*100.0
            if alan > 0 and HEDEF_DIRENC_KISALTMA:
                hedef = min(hedef, giris*(1+max(0.0, alan*0.90)/100.0))
    else:
        pivot_stop = swing_high+tampon
        pivot_mesafe = (pivot_stop-giris)/giris*100.0
        yuzde_stop = max(taban_mesafe, pivot_mesafe) if 0 < pivot_mesafe <= max(1.25*taban_mesafe, atr_pct*1.35) else taban_mesafe
        stop = giris*(1+yuzde_stop/100.0)
        hedef = giris*(1-hedef_pct/100.0)
        # Yalnızca anlamlı uzaklıktaki yerel dip destek kabul edilir.
        l_ser = d["Low"].astype(float).tail(30).reset_index(drop=True)
        dip_mask = (l_ser <= l_ser.shift(1)) & (l_ser <= l_ser.shift(-1))
        destekler = l_ser[dip_mask & (l_ser < giris - 0.35*atr)]
        if not destekler.empty:
            yakin_destek = float(destekler.max())
            alan = (giris-yakin_destek)/giris*100.0
            if alan > 0 and HEDEF_DIRENC_KISALTMA:
                hedef = max(hedef, giris*(1-max(0.0, alan*0.90)/100.0))
    # STOP BANDI: genişleyen ATR/pivot stopu tavanda tutulur, çok dar stop tabana çekilir.
    yuzde_stop = min(max(yuzde_stop, STOP_MIN_PCT), STOP_MAX_PCT)
    stop = giris*(1-yuzde_stop/100.0) if long else giris*(1+yuzde_stop/100.0)
    # HEDEF HER ZAMAN RİSKİN ÜSTÜNDE: net hedef = RR_MIN_NET x (stop + giriş/çıkış komisyonu) olacak şekilde alt sınır.
    # Direnç/destek kısaltması ya da tablo hedefi bu sınırın altına düşemez; stop genişlerse hedef de büyür.
    risk_pct = yuzde_stop + 2.0*KOMISYON_TAKER_ORAN*100.0
    hedef_alt = RR_MIN_NET*risk_pct + (KOMISYON_TAKER_ORAN + KOMISYON_MAKER_ORAN)*100.0
    hedef_mesafe_ham = abs(hedef-giris)/giris*100.0
    hedef_mesafe = max(hedef_mesafe_ham, hedef_alt)
    hedef = giris*(1+hedef_mesafe/100.0) if long else giris*(1-hedef_mesafe/100.0)
    # Risk/getiri yetersiz diye giriş REDDEDİLMEZ: stop/hedef puan tablosuna göre verilir, işlemi engelleyen mesaj yok.
    return float(stop), float(hedef), float(atr), float(yuzde_stop), ""


# ------------------------------------------------------------------ MAE / MFE
def mae_mfe_hesapla(mumlar, long_mi, giris, baslangic_ms, bitis_ms):
    if mumlar is None or len(mumlar) == 0 or not giris:
        return None
    zs = mumlar["timestamp"]
    if np.issubdtype(zs.dtype, np.number):
        ms = zs.astype("int64").values
    else:
        ms = ((pd.to_datetime(zs, utc=True) - pd.Timestamp("1970-01-01", tz="UTC")) // pd.Timedelta(milliseconds=1)).values.astype("int64")
    sec = (ms > baslangic_ms) & (ms <= bitis_ms)
    if not sec.any():
        return None
    ust = float(mumlar["High"].astype(float).values[sec].max())
    alt = float(mumlar["Low"].astype(float).values[sec].min())
    if long_mi:
        mae, mfe = (giris - alt) / giris * 100.0, (ust - giris) / giris * 100.0
    else:
        mae, mfe = (ust - giris) / giris * 100.0, (giris - alt) / giris * 100.0
    return max(0.0, mae), max(0.0, mfe)

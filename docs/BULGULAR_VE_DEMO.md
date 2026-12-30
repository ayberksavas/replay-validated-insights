# Bulgular ve demo rehberi

30 Aralık 2026. Sayıların kaynağı: `docs/CULPRIT.md`, `docs/BUG_FINDING.md`, `docs/KB_COMPARE.md`, `docs/NEXT_CHANGE.md`, `runs/api_2026_12/`.
İleride denenecekler: `docs/GELECEK_PLANI.md`.

## Kısa özet

- **Zaman makinesi:** Bir projenin geçmişini adım adım oynatıyoruz. Araç o anda yalnızca o güne kadar olanı görüyor. Tahminini sonra gerçekte
  olanla karşılaştırıyoruz.
- **Bilgi tabanı düzeltme yazmaya yardım etmedi.** Bir düzeltmede geçen isimlerin %92'si zaten güncel kodda, yalnızca geçmişte olan %1,5.
- **"Bu hatayı hangi commit çıkardı?" sorusunda işe yarıyor.** LLM kullanmadan, 115 gerçek hata raporunun %56'sında doğru commit ilk 5'te.
  En iyi basit git araması %43.
- **Geçmiş hatalardan öğrenmek riskli commit bulmayı iyileştirdi:** 879 hatanın 449'u. Elle yazılmış formül 349, yalnızca commit boyutu 393.
- **Token tasarrufumuz gerçek:** Aynı commit'leri düz LLM'e göre 6 kat ucuza okuyoruz ve kalitede ölçülebilir bir kayıp görmedik.

## 1. Bilgi tabanıyla neler denedik?

### Claude'un issue çözmesine yardım (Haiku, click ve python-on-whales)
Çoğu Ayberk'in çalışması. Ölçü: gerçek düzeltmenin testlerinden geçen yama.

| Denenen | Sonuç |
|---|---|
| Hiçbir şey (yalnız Claude) | 51 issue'da 13 |
| Otomatik wiki | 51'de 11 |
| Geçmiş hatalardan yazılmış dersler | 50'de 13 (yalnız Claude: 13, alakasız dersler: 12) |
| Eksik kodu bir kez isteyebilme (bilgi tabanı yok) | **51'de 18** |
| Aynısı + benzer eski değişikliklerin kodu | 51'de 18 |
| Bütün dosyalar, sınırsız istek (yalnız click) | **34'te 11** |
| Aynısı + bilgi tabanının tamamı (yalnız click) | 34'te 10 |

**Ders:** Daha çok kod göstermek işe yaradı. Üstüne geçmişi eklemek ölçülebilir bir fark yaratmadı. Örnek küçük olduğu için "işe yaramaz" değil,
"fayda gösterilemedi" demek doğru.

### Değişecek dosyayı tahmin etme
- Claude'un ilk tahmini 61 issue'da %74, LLM'siz yöntemimiz %46.
- Benzer eski işlere bakmak (`kb_history`) LLM'siz yöntemi 237 görevde %43'ten %49'a çıkardı. Kazanç yalnızca pull request'lerde, issue'larda yok.

### Hata çıkaracak commit'i bulma (LLM yok)

| Denenen | Sonuç |
|---|---|
| Geçmiş sayımlarıyla elle formül (`kb_heuristic`) | 879 hatada 349, yalnızca boyuta bakmaktan (393) kötü |
| Fonksiyon bazında geçmiş | Güvenilir bir katkı yok |
| Yalnızca Django'dan öğrenme (`kb_change`) | Django'da iyi, dört yeni projede boyutu geçemedi |
| **Diğer projelerin hatalarından öğrenme (`kb_bugs`)** | **879'da 449** |

`kb_bugs` her yerde iyi değil: python-on-whales'te 67 hatanın 25'ini buldu, yalnızca boyuta bakmak 32'sini buluyor.

### Hatayı çıkaran commit'i bulma (LLM yok)

| 115 gerçek rapor, her birinde yaklaşık 1.300 aday commit | İlk tahmin | İlk 5 |
|---|---|---|
| Git araması (yalnız başlık) | %17 | %43 |
| Git bilgileri, aynı öğrenme yöntemiyle (*) | %21 | %36 |
| **Bilgi tabanı** | **%41** | **%56** |

(*) Tekrarlanan raporlar birden çok kez sayılmış. Bu satır yeniden hesaplanamadı (`docs/CULPRIT.md`).

Başarı ölçütü testten önce yazılmıştı ve geçildi. meson projesinde kazanç yok (%36'ya karşı %36).

## 2. Yeni API testleri (Haiku 5.5, toplam 3,27 $)

### Test 1: Bilgi tabanı, Claude'un suçlu commit'i bulmasına yardım ediyor mu?

| 115 gerçek rapor | İlk tahmin | İlk 5 | 1.000 rapor |
|---|---|---|---|
| Düz LLM: yılın bütün commit başlıkları tek istekte | %34 | %53 | 4,00 $ |
| Claude git'te kendi arıyor | %45 | %59 | **0,59 $** |
| Git aramasının ilk 20'si + Claude | %39 | %56 | 1,22 $ |
| **Bilgi tabanının ilk 20'si + Claude** | **%48** | **%62** | 1,56 $ |
| Bilgi tabanı + Claude git'te de arıyor | %43 | %61 | 0,60 $ |
| Bilgi tabanı, LLM yok | %41 | %56 | **0 $** |

- **Asıl karşılaştırma kesin değil:** Bilgi tabanının listesi, git aramasının listesinden ilk 5'te 6,1 puan iyi (%95 aralık -3,0 ile +15,2).
  İlk tahminde fark daha büyük: %48'e karşı %39 (+1,3 ile +18,3), ama bu baştan seçtiğimiz ölçüt değildi.
- **Git'te kendi arayan Claude'u geçemedik.** İlk 5'te %62'ye karşı %59, yani berabere. Üstelik o yöntem daha ucuz.
- **Bilgi tabanının güçlü yanı:** Hiç LLM kullanmadan, bedava ve birkaç saniyede bu sonuca yaklaşıyor.
- **Daha çok düşünmek yardım etmedi.** Orta düşünme seviyesinde sonuçlar aynı kaldı ya da düştü (0,66 $).

### Test 2: Haiku riskli commit'lerde `kb_bugs`'a bir şey katıyor mu?

| 60 ay, 4.356 commit, 193 hata | En riskli %20'de yakalanan | AUC | Benzer boyutlular arasında |
|---|---|---|---|
| Yalnızca boyut | 91 | 0,715 | 0,537 |
| Elle formül | 79 | 0,676 | 0,555 |
| `kb_bugs` (bedava) | 103 | 0,737 | 0,622 |
| Haiku | 104 | 0,766 | **0,709** |
| Haiku + `kb_bugs` | 104 | **0,774** | 0,698 |

(0,5 yazı tura demek.) Haiku fazladan hata yakalatmadı, ama sıralamayı iyileştirdi: aynı boyuttaki iki commit'ten hangisinin hatalı olduğunu daha iyi ayırıyor.

### Test 3: Token tasarrufu
Aynı commit'ler iki yolla okutuldu. Sonuç bir sonraki bölümde.

**Bütün testler için uyarı:** Projeler herkese açık ve Haiku'nun bilgisi Haziran 2026'ya kadar geliyor. Bazı hataları hatırlıyor olabilir. Bu, Claude'lu
bütün yöntemleri etkiler, LLM'siz olanları etkilemez.

## 3. Token tasarrufu düz LLM'e göre ne kazandırıyor?

**Düz LLM:** her commit için ayrı istek, diff'in tamamı. **Bizimki:** aşağıdaki yöntemler.

| Yöntem | Ne yapıyor? |
|---|---|
| Diff kısaltma | Yalnızca değişen kod satırları gidiyor, uzun diff kesiliyor |
| Paketleme | 20 commit tek istekte, talimatlar bir kez gönderiliyor |
| Kısa cevap | Claude yalnızca numara ve puan dönüyor. Çıktı, girdiden 5 kat pahalı |
| Ön eleme | Bedava yöntem önce sıralıyor, Claude yalnızca şüpheli olanları okuyor |
| Prompt cache | Tekrarlanan metin %90 indirimli okunuyor |
| Cevap kaydı | Aynı soru ikinci kez sorulmuyor: tekrar 0 $ |

### Gerçekten ölçülen (Haiku, 4.356 commit)

| | Commit başına token | 1.000 commit | Yakalanan hata (ikisinin de bitirdiği 55 ayda, 163 hata) |
|---|---|---|---|
| Düz LLM | 2.510 | 0,293 $ | 94 |
| **Bizimki** | **409** | **0,046 $** | 90 |

- **6,3 kat ucuz.** 4 hatalık fark şansla açıklanabilir (%95 aralık -%11 ile +%6). Yani küçük bir kayıp olabilir, büyük bir kayıp görünmüyor.
- **Ön eleme de eklenirse:** Haiku yalnızca `kb_bugs`'ın seçtiği %30'u okuduğunda 193 hatanın 106'sı yakalanıyor (hepsini okuyunca 104).
  Maliyet yaklaşık 0,014 $, yani **düz LLM'den yaklaşık 21 kat ucuz**. Karşılığında genel sıralama zayıflıyor (AUC 0,774 yerine 0,741). Bu oran sonuç görüldükten sonra denendi.
- **Prompt cache:** Git'te arayan Claude'un girdi maliyetini %59 düşürdü.

### Büyük modelde kazanç büyür
Aynı token sayısıyla hesap. Ölçülmedi, liste fiyatından çarpıldı.

| 1.000 commit | Düz LLM | Bizimki | Ön elemeyle |
|---|---|---|---|
| Haiku 5.5 | 0,29 $ | 0,05 $ | 0,01 $ |
| Sonnet 5.6 | 5,85 $ | 0,93 $ | 0,28 $ |
| Opus 5.6 | 11,70 $ | 1,86 $ | 0,56 $ |

**Hocaya anlatırken:** "Haiku'da fark birkaç cent. Asıl değeri, aynı işi büyük modelle ya da her commit'te yapabilmek."

## 4. Demoda ne gösterebiliriz?

Hiçbiri API anahtarı istemiyor. Repo klasöründe, PowerShell'de çalıştırın. Süreler bu bilgisayarda ölçüldü.

**1. Zaman makinesi (15 sn).** Geçmişi adım adım oynatır, sonunda geleceğe bakma denemelerinin 7'sinin de engellendiğini gösterir.
```powershell
.venv\Scripts\tm.exe demo gabrieldemarmiesse/python-on-whales --from 2023-01-01 --to 2023-07-01 --llm dry-run --predictors random,kb_heuristic,kb_bugs --html data/demo_canli.html
```
Buradaki tabloda çok az hata var. Yöntem karşılaştırması için kullanmayın, yalnızca sistemin nasıl çalıştığını gösterin.

**2. Suçlu commit'i bulma (3 sn).** Gerçek bir hata raporu verin, gerçek suçlu 1. sırada çıkar.
```powershell
.venv\Scripts\python -m timemachine.culprit find data/yt-dlp__yt-dlp "[Version 2023.01.02] /etc/yt-dlp.conf is not loaded" --at 2023-01-05
```
Bulamadığı bir örnek (dürüst olmak için iyi):
```powershell
.venv\Scripts\python -m timemachine.culprit find data/qutebrowser__qutebrowser "AttributeError when right-clicking download bar" --at 2021-01-29
```
Bu komutun modeli bu raporlardan da öğrendi. Kanıt bu örnek değil, 115 raporluk tablodur.

**3. Hata bulucu (37 sn).** 449 / 393 / 349 tablosunu baştan üretir.
```powershell
.venv\Scripts\python -m timemachine.learnbugs data/django__django:2020-01-01:2025-07-01 data/gentoo__portage:2011-01-01:2025-12-01 data/mesonbuild__meson:2018-01-01:2025-12-01 data/yt-dlp__yt-dlp:2021-01-01:2025-12-01 data/qutebrowser__qutebrowser:2014-01-01:2025-12-01
```

**4. Claude karşılaştırması, kayıtlı cevaplardan (29 sn, 0 $).** Cevap kaydının ne işe yaradığını da gösterir.
```powershell
.venv\Scripts\python -m timemachine.culprit_llm data/qutebrowser__qutebrowser --weights runs/culprit/result.json --arms list,git20,kb20
```
Bu yalnızca 14 raporluk qutebrowser, bilgi tabanının en iyi göründüğü proje. Sonuç olarak 115 raporun tablosunu gösterin (`runs/culprit/recount.txt`).

**5. Hazır rapor (anında).** Claude'un yazdığı yamalar, gerçek düzeltmelerin yanında:
```powershell
start data\gabrieldemarmiesse__python-on-whales\nextchange_report_haiku.html
```

### Önerilen akış (10 dakika)
1. Sorun: geçmişten öğrenen bir araç, geleceği görmeden nasıl test edilir? (1 dk)
2. Zaman makinesi, canlı (2 dk)
3. "Bilgi tabanı düzeltmeye yardım etmedi, nedenini bulduk": %92 tablosu (2 dk)
4. Suçlu commit'i bulma, canlı, sonra 115 raporluk tablo (2 dk)
5. Token tasarrufu: 6 kat (2 dk)
6. Sınırlar ve sıradaki adım (1 dk)

Demo öncesi komutları bir kez çalıştırın. `data/` klasörü git'te yok, yani demo bu bilgisayarda yapılmalı.

### Gelebilecek sorular
- **"Bilgi tabanı gereksiz mi?"** Düzeltme yazarken fayda gösteremedik. Hatanın kaynağını bulurken LLM'siz yöntemler arasında açık ara en iyisi.
- **"Claude zaten git'te arayabiliyor, neden gerek var?"** Haklı soru. İlk 5'te berabereler. Bizimki bedava, saniyeler sürüyor ve kod dışarı çıkmıyor.
- **"Sonuçlar güvenilir mi?"** Öğrenen yöntemleri hiç görmedikleri projede test ettik, suçlu bulmada ölçütü önceden yazdık. Yine de bütün hataların neredeyse yarısı kaçıyor.

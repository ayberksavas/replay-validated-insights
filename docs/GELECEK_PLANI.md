# İleride neler deneyebiliriz?

30 Aralık 2026. Şimdiye kadarki sonuçlar: `docs/BULGULAR_VE_DEMO.md`. Maliyetler Haiku 5.5 içindir ve eldeki koşulardan tahmin edildi.

## Şimdiye kadar öğrendiklerimiz
1. Geçmişi Claude'un promptuna metin olarak eklemek fayda göstermedi. Yeni metin türleri denemek öncelik olmamalı.
2. Geçmiş, cevabı yalnızca geçmişte olan sorularda işe yarıyor.
3. Geçmişteki hatalar, eğitim verisi olarak metinden daha değerli.
4. Claude'a araç vermek (kod isteme, git'te arama) hazır bilgi vermekten daha çok kazandırdı.

## Öncelik sırası

| # | Deney | Neden | Maliyet | Ne zaman bırakırız? |
|---|---|---|---|---|
| 1 | Bilgi tabanını Claude'a **araç** olarak vermek | Git'te arayan Claude en güçlü rakibimiz | ~0,3 $ | İlk 5'te git'te arayan Claude'u 5 puan geçemezse |
| 2 | Daha çok gerçek hata raporu | 138 rapor, 5-6 puanlık farkı kanıtlamaya yetmiyor | 0 $ | Bırakma ölçütü yok, diğer deneylerin şartı |
| 3 | Claude'un kendi yamasını test etmesi | 23 başarısız yamanın 3'ü yalnızca başka bir testi bozuyordu | ~1 $ | Aynı issue'larda en az 3 fazla çözüm gelmezse |
| 4 | `kb_bugs`'ı yeni projelerde kör test | Şu ana kadarki test tam kör değildi | 0 $ | Boyutu geçemezse |
| 5 | Claude'a puan yerine **kanıtlanabilir hata** sormak | Haiku sıralamayı iyileştirdi ama fazladan hata bulmadı | ~1 $ | Bulduğu hataların yarısından azı doğrulanırsa |
| 6 | Üç aşamalı eleme: bedava yöntem, Haiku, büyük model | 21 kat tasarruf sonuç görüldükten sonra bulundu | ~2-3 $ | Yakalanan hata sayısı düşerse |

### 1. Bilgi tabanını araç yapmak
Bugün Claude'a hazır bir liste veriyoruz. Bunun yerine git aramasının yanına bir `bilgi_tabani(soru)` aracı koyalım: Claude istediği kelimelerle, istediği
kadar sorsun. Karşılaştırma: aynı Claude, aynı istek sayısı, tek fark bu araç. İlk işimiz bu olmalı, çünkü "neden bilgi tabanı?" sorusunun cevabı burada.

### 2. Daha çok gerçek rapor
- 5-6 puanlık bir farkı güvenle görmek için kabaca 500-600 rapor gerekir.
- Django'nun ve Gentoo'nun (portage) hataları GitHub'da değil, kendi sitelerinde. Oralardan toplamak en hızlı büyüme yolu.
- meson'da neden kazanç olmadığına bu sırada bakılmalı.

### 3. Yamayı teslim etmeden test etmek (Ayberk'in yol haritasında da ilk sırada)
Claude yamasını o günkü testlerle çalıştırır, bozulan testi görür ve düzeltir. Testleri çalıştırmak için çalışan bir Docker gerekiyor.
**Bilgi tabanının yeri:** hangi testlerin önce çalıştırılacağını seçmek.

### 4. `kb_bugs` için kör test
Geliştiricileri suçlu commit'i mesajda yazan 3-5 yeni proje. Kod ve ağırlıklar aynı kalır, plan önceden yazılır.
python-on-whales'te neden kötü olduğu da incelenmeli (67 hatada 25, yalnızca boyut 32).

### 5. Puan değil, kanıt
"Bu commit ne kadar riskli?" yerine "hangi satır, hangi girdiyle, nasıl bozulur? Bir test yaz." Test eski kodda geçip yeni kodda kalıyorsa hata kanıtlanmış
olur. Pahalı olduğu için yalnızca `kb_bugs`'ın seçtiği %10-20'ye uygulanmalı.

### 6. Üç aşamalı eleme
`kb_bugs` %30'u seçer (bedava), Haiku onları okur, büyük model yalnızca ilk %5'e bakar. Oranlar yeni aylarda, önceden yazılarak test edilmeli.

## Cevabı yalnızca geçmişte olan başka sorular
- **Bu hata daha önce bildirildi mi?** Doğru cevap GitHub'da "duplicate of" olarak hazır. Altyapımız var (Output 3), yeterli veri yok.
- **Bu daha önce denenip geri alındı mı?** Geri alınan commit'ler git'te yazılı.
- **Bu dosyayla birlikte başka ne değişmeli?** Gerçek commit'lerden bir dosyayı gizleyip tahmin ettirebiliriz.
- **Bu kod neden böyle?** Kullanıcı için çok değerli, ama otomatik puanlaması zor.

## Maliyeti daha da düşürmek
- **Batch API:** Sonuç hemen gerekmiyorsa %50 indirim. Gece çalışan taramaya uygun. Henüz kullanmıyoruz.
- **Uzun promptlardan kaçınmak:** Haiku'da 100.000 token'ı geçen istek 5 kat pahalı. Program maliyeti doğru hesaplıyor, ama böyle bir isteği engellemiyor.
- **Paket boyutu:** 20 yerine 40 commit denenebilir. Kaliteyi düşürmediği ölçülmeli.

## Yapmamamız gerekenler
- Yeni wiki, ders ya da not biçimleri denemek. Üç ayrı biçimi fayda göstermedi.
- Sonucu gördükten sonra ölçüt seçmek. Ölçüt ve bırakma kuralı önce yazılmalı (örnek: `runs/culprit/PLAN.txt`).
- Tek projede iyi çıkan sonucu genellemek. Django'daki büyük kazanç dört yeni projede tekrarlanmadı.
- Modelin hatırlama ihtimalini unutmak. Son testlerde bilgi tarihinden (Haiku için Haziran 2026) sonraki hatalar ayrıca raporlanmalı.

## Önerilen sıra
1. Hafta: daha çok rapor toplamak (2) ve planı yazmak.
2. Hafta: bilgi tabanını araç yapmak (1) ve bir kez test etmek.
3. Hafta: `kb_bugs` kör testi (4) ve yamayı test etme (3).
4. Hafta: sonuçlara göre 5 ya da 6.

"""
Automio V1.48.6.10 — Conservative Arabic & Multilingual Text Normalizer.
Eliminates context-free prefix/suffix character slicing.
Protects loanwords and nouns (بليزر, بنطلون, فستان, كولكشن, etc.) while
supporting attached proclitics (الـ, بالـ, للـ, فالـ, كالـ, والـ) and Egyptian slang.
"""
import re
from typing import List, Set

TASHKEEL_REGEX = re.compile(r"[\u0617-\u061A\u064B-\u0652\u0670]")
TATWEEL_REGEX = re.compile(r"\u0640")
ALEF_VARIANTS = re.compile(r"[إأآٱ]")
ARABIC_DIGITS_MAP = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")

ROOT_PRESERVED_WORDS: Set[str] = {
    "بليزر", "بنطلون", "فستان", "كولكشن", "كوتشي", "كرفتة", "كرفته",
    "فانلة", "فانله", "كارتونة", "كارتونه", "لوكيشن", "فاتورة", "فاتوره",
    "بطاقة", "بطاقه", "بلوزة", "بلوزه", "بوليصة", "بوليصه", "بيانات", "بوابة", "بوابه",
    "وثيقة", "وثيقه", "وسيلة", "وسيله", "وديعة", "وديعه", "لوائح", "بريد", "بدائل", "بديل",
    "بضاعة", "بضاعه", "لباس", "لوجو", "طريقة", "طريقه", "سياسة", "سياسه", "كفالة", "كفاله"
}

COLLOQUIAL_SYNONYMS = {
    "بكام": "سعر فلوس",
    "كام": "سعر تكلفة",
    "تمن": "سعر",
    "عاوز": "اريد طلب",
    "عايز": "اريد طلب",
    "فين": "مكان عنوان",
    "ازاي": "كيفية طريقة",
    "شحن": "توصيل شحنة مندوب",
    "دليفري": "توصيل شحن",
    "توصيل": "شحن دليفري مندوب",
    "استرجاع": "ترجيع استبدال مرتجع return refund exchange",
    "مرتجع": "ترجيع استرجاع استبدال return refund",
    "استبدال": "ترجيع استرجاع بديل exchange swap",
    "ابدل": "استبدال ترجيع swap exchange",
    "ارجع": "استرجاع ترجيع return refund",
    "فلوس": "استرداد مبلغ مالي كاش refund money",
    "كاش": "دفع استلام نقد cash delivery",
    "فصال": "مفاصلة تخفيض خصم",
    "ديفوه": "عيب صناعة تلف مشكلة defect",
    "الحاجة": "المنتج الطلب البضاعة الشحنة",
    "الحاجه": "المنتج الطلب البضاعة الشحنة",
    "حوالة": "تحويل انستاباي فودافون كاش دفع بنكي",
    "حواله": "تحويل انستاباي فودافون كاش دفع بنكي",
    "سمبل": "عينة تيست تجربة sample",
    "ملخبط": "خطأ عيب مختلف غلط",
    "شوز": "حذاء جزمة كوتشي footwear shoes sneakers",
    "جزمة": "حذاء شوز footwear shoes sneakers",
    "حذاء": "جزمة شوز footwear shoes sneakers",
    "جاكيت": "معطف بالطي jacket coat",
    "الغي": "الغاء كنسل cancel cancellation",
    "الغاء": "الغي كنسل cancel cancellation",
    "خصم": "تخفيض كود discount promo sale coupon",
    "تخفيض": "خصم sale promo discount",
    "تصفية": "خصم sale flash clearance discount",
    "تصفيه": "خصم sale flash clearance discount",
    "كود": "كوبون promo code voucher coupon",
    "كوبون": "كود promo code voucher coupon",
    "سوستة": "سوسته zipper zip zips hardware",
    "سوسته": "سوستة zipper zip zips hardware",
    "طباعة": "طباعه print printing ink screenprinting",
    "طباعه": "طباعة print printing ink screenprinting",
    "تالف": "عيب صناعة defective damage damaged wrong",
    "الدعم": "خدمة العملاء support care whatsapp official",
    "اول": "اولى first buyer welcome",
    "الاولى": "اولى first buyer welcome",
    "ضمان": "كفالة warranty guarantee صناعة عيوب",
    "عيوب": "ضمان كفالة صيانة",
    "صناعة": "ضمان جودة خامة",
    "تصمد": "جودة متانة خامة",
    "خامة": "ماتريال مادة جودة طبيعي",
    "مجاني": "free zero",
    "مجانا": "free zero",
    "هودي": "hoodie hoodies fleece",
    "الوان": "colors color print",
    "الوانها": "colors color print",
    "الواتساب": "whatsapp official care support",
    "واتساب": "whatsapp official care support",
    "اداره": "management official care support",
    "الاداره": "management official care support",
    "خصومات": "discounts discount sale promo",
    "نقل": "shipping delivery freight transport توصيل شحن",
    "اسيوط": "الصعيد صعيد",
    "سوهاج": "الصعيد صعيد",
    "قنا": "الصعيد صعيد",
    "اقصر": "الصعيد صعيد",
    "اسوان": "الصعيد صعيد",
    "منيا": "الصعيد صعيد",
    "شرم": "سيناء سينا",
    "غردقة": "البحر الاحمر",
}

ARABIZI_MAP = {
    "shahn": "شحن توصيل مصاريف",
    "delivery": "توصيل شحن مصاريف",
    "delivry": "توصيل",
    "shipping": "شحن توصيل مصاريف",
    "courier": "مندوب شحن",
    "kam": "كام سعر",
    "be kam": "بكام سعر",
    "bekam": "بكام سعر",
    "cost": "مصاريف تكلفة سعر",
    "costs": "مصاريف تكلفة سعر",
    "price": "سعر بكام",
    "retorn": "ترجيع استرجاع استبدال",
    "return": "ترجيع استرجاع استبدال",
    "exchange": "استبدال استرجاع ترجيع",
    "policy": "سياسة شروط",
    "regan": "ترجيع استرجاع",
    "refund": "استرداد فلوس مرتجع",
    "feen": "فين مكان",
    "ezay": "ازاي كيفية",
    "floos": "فلوس استرداد مبلغ",
    "cairo": "القاهرة",
    "giza": "الجيزة",
    "governorates": "محافظات",
    "payment": "دفع كاش",
    "pay": "دفع كاش",
    "shoes": "جزمة حذاء شوز footwear",
    "jacket": "جاكيت معطف بالطي",
    "waterproof": "ووتر بروف مياه",
    "discount": "خصم اوفر عرض",
    "offer": "عرض خصم",
    "warranty": "ضمان كفالة",
    "order": "طلب اوردر",
    "cancel": "الغاء الغي كنسل",
    "packaging": "علبة كرتونة اصلية",
    "minimum": "تتجاوز ادنى",
    "spend": "طلبات شراء",
}

STOPWORDS: Set[str] = {
    "هل", "ما", "ماذا", "كيف", "اين", "كم", "من", "عن", "على", "في", "هو", "هي", "لو",
    "عايز", "عاوز", "اعرف", "ينفع", "ممكن", "ايه", "ليه", "بتاعي", "معايا", "بتقبلوا", "عندكم",
    "what", "is", "the", "how", "can", "do", "you", "my", "to", "for", "are", "of", "in", "it"
}


def normalize_arabic(text: str) -> str:
    """Normalizes Arabic orthography (tashkeel, alef, ta marbuta, digits)."""
    if not text:
        return ""
    s = text
    s = TASHKEEL_REGEX.sub("", s)
    s = TATWEEL_REGEX.sub("", s)
    s = ALEF_VARIANTS.sub("ا", s)
    s = s.replace("ة", "ه").replace("ى", "ي")
    s = s.translate(ARABIC_DIGITS_MAP)
    return s.lower().strip()


def normalize_arabic_searchable(text: str) -> str:
    """Normalizes text with conservative attached-proclitic peeling and domain synonym expansion."""
    if not text:
        return ""

    base = normalize_arabic(text)
    words = base.split()
    expanded_words: List[str] = []

    # Contextualize cash / wallet mentions across the utterance
    has_wallet_context = any(w in base for w in ["فودافون", "اورنج", "اتصالات", "وي", "محفظه", "محفظة", "انستاباي"])

    for w in words:
        clean_w = re.sub(r"[^\w]", "", w)
        if not clean_w:
            continue
        expanded_words.append(clean_w)

        # Conservative attached-proclitic peeling (only when attached to الـ)
        stems_to_expand = []
        if clean_w not in ROOT_PRESERVED_WORDS:
            if (clean_w.startswith("بال") or clean_w.startswith("كال") or clean_w.startswith("فال") or clean_w.startswith("وال")) and len(clean_w) > 5:
                stems_to_expand.append(clean_w[1:])    # ال...
                stems_to_expand.append(clean_w[3:])    # bare stem
            elif clean_w.startswith("لل") and len(clean_w) > 4:
                stems_to_expand.append("ال" + clean_w[2:])
                stems_to_expand.append(clean_w[2:])
            elif clean_w.startswith("ال") and len(clean_w) > 4:
                stems_to_expand.append(clean_w[2:])

        for st in stems_to_expand:
            if st and st not in expanded_words:
                expanded_words.append(st)
            if st in COLLOQUIAL_SYNONYMS:
                expanded_words.extend(COLLOQUIAL_SYNONYMS[st].split())

        if clean_w in COLLOQUIAL_SYNONYMS:
            if clean_w == "كاش" and has_wallet_context:
                expanded_words.extend(["محفظة", "الكترونية", "تحويل", "wallet"])
            else:
                expanded_words.extend(COLLOQUIAL_SYNONYMS[clean_w].split())

        # Safe pronominal suffix detachment (ها, هم, نا)
        if clean_w not in ROOT_PRESERVED_WORDS and len(clean_w) > 5:
            suf = None
            if clean_w.endswith("ها") or clean_w.endswith("هم") or clean_w.endswith("نا"):
                suf = clean_w[:-2]
            if suf and suf not in ROOT_PRESERVED_WORDS and suf not in expanded_words:
                expanded_words.append(suf)
                if suf in COLLOQUIAL_SYNONYMS:
                    expanded_words.extend(COLLOQUIAL_SYNONYMS[suf].split())

    lower_orig = text.lower()
    for phrase, equiv in ARABIZI_MAP.items():
        if phrase in lower_orig:
            expanded_words.extend(equiv.split())

    return " ".join(expanded_words)


def build_search_tokens(query: str) -> List[str]:
    """Extracts substantive search tokens, filtering conversational stopwords."""
    norm = normalize_arabic_searchable(query)
    tokens = []
    for token in norm.split():
        if token not in STOPWORDS and len(token) > 1 and token not in tokens:
            tokens.append(token)
    return tokens

"""Opt-in examples for customer conversations. Never seed invented store policies."""

from copy import deepcopy
from typing import Any, Dict, List


def _rule(title, instruction, category, topics, priority, examples):
    return {
        "title": title,
        "instruction": instruction,
        "category": category,
        "priority": priority,
        "active_for_platforms": [],
        "active_for_topics": topics,
        "examples": [{"customer": question, "reply": answer} for question, answer in examples],
    }


DEFAULT_INSTRUCTIONS = [
    _rule(
        "مصاريف التوصيل · Delivery",
        "Use the verified delivery policy. If a location is needed, ask only for the missing city or area.",
        "service",
        ["shipping"],
        85,
        [
            ("الشحن بكام؟", "التوصيل لأنهي محافظة عشان أراجع التكلفة؟"),
            ("التوصيل سعره كام؟", "ممكن أعرف المحافظة عشان أراجع تكلفة الشحن؟"),
            ("How much is shipping?", "Which city should I check delivery costs for?"),
            ("How much does delivery cost?", "Which city are we delivering to?"),
        ],
    ),
    _rule(
        "اختيار المقاس · Sizing",
        "Use the size chart for the selected item. Ask which item if it is unclear. Never guess the fit.",
        "product_knowledge",
        ["sizing"],
        70,
        [
            ("مش عارف مقاسي", "بتختار مقاس أنهي موديل؟"),
            ("محتاج أعرف مقاسي", "ممكن تبعت اسم الموديل عشان نراجع جدول المقاسات؟"),
            ("How do I pick my size?", "Which item would you like to check the size chart for?"),
            ("How do I choose a size?", "Which style are you looking at?"),
        ],
    ),
    _rule(
        "طلبات الاسترجاع · Returns",
        "Acknowledge the request. Check the verified return or exchange terms before discussing eligibility or a refund.",
        "service",
        ["returns"],
        90,
        [
            ("عايز أرجع الطلب", "حاضر، ممكن أعرف استلمت الطلب إمتى؟"),
            ("ممكن استرجاع الأوردر؟", "ممكن تقولّي تاريخ الاستلام عشان نراجع شروط الاسترجاع؟"),
            ("ممكن أبدل الطلب؟", "تحب تبدّل أنهي منتج؟"),
            ("محتاج استبدال الأوردر", "ممكن تقولّي أنهي قطعة عايز تبدّلها؟"),
            ("Can I exchange my order?", "Which item would you like to exchange?"),
            ("How do I exchange an item?", "Which item are you looking to exchange?"),
            ("Can I return my order?", "When did you receive the order? I can check the return terms."),
            ("How do I return an order?", "When was your order delivered?"),
        ],
    ),
    _rule(
        "اعتراض على السعر · Budget",
        "Respect the customer's budget. Suggest a lower-priced in-stock alternative only when verified.",
        "sales",
        ["discount"],
        60,
        [
            ("السعر غالي عليا", "فاهمك، تحب أدور على اختيارات في حدود كام؟"),
            ("غالي عليا", "إيه الميزانية اللي تناسبك؟"),
            ("This is too expensive", "What budget would work better for you?"),
            ("That's too expensive", "What price range should I look at?"),
        ],
    ),
    _rule(
        "مشكلة في المنتج · Damaged items",
        "Acknowledge a damaged item before selling. Request details privately without guaranteeing a refund.",
        "service",
        ["complaint"],
        95,
        [
            ("المنتج وصل مكسور", "آسف إن المنتج وصلك كده. ممكن تبعت لنا صورة للتلف في رسالة خاصة؟"),
            ("المنتج وصل تالف", "حقك علينا. ممكن تبعت صورة للمنتج في رسالة خاصة؟"),
            (
                "My order arrived broken",
                "I’m sorry it arrived damaged. Could you send a photo in a private message?",
            ),
            ("My order arrived damaged", "Sorry about the damage. Could you share a photo privately?"),
        ],
    ),
]


def get_default_instructions() -> List[Dict[str, Any]]:
    return deepcopy(DEFAULT_INSTRUCTIONS)


def get_instructions_by_category(category: str) -> List[Dict[str, Any]]:
    return [i for i in get_default_instructions() if i["category"] == category]


def get_instructions_by_platform(platform: str) -> List[Dict[str, Any]]:
    return [
        i
        for i in get_default_instructions()
        if not i["active_for_platforms"]
        or "all" in i["active_for_platforms"]
        or platform in i["active_for_platforms"]
    ]

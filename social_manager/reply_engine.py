# -*- coding: utf-8 -*-
"""
AI Reply Intelligence Engine (bilingual VI / EN):
- Classifies comments into all 13 categories.
- Uses an evidence-based FITNESS knowledge base.
- Generates natural, concise, non-repetitive contextual replies in the commenter's language.
- Always flags medical/injury, complaints, spam, scams, misinformation, and harmful content for escalation/moderation.
"""

from __future__ import annotations

import re
from typing import Any

from .policy_engine import ESCALATED_CATEGORIES
from .storage import text_fingerprint

VI_HINT_RE = re.compile(
    r"[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]"
    r"|\b(tập|giảm|bụng|bài tập|cho hỏi|có nên|tuyệt|hay quá|cảm ơn|đau|lưng|lừa đảo|lịch tập|người mới)\b",
    re.I,
)

CATEGORY_RULES: list[tuple[str, re.Pattern[str], str, str]] = [
    ("scam", re.compile(r"(crypto|forex|whatsapp\s*\+|telegram\s*@|earn\s*\$?\d+\s*/?\s*day|invest\s+now|dm\s+for\s+profit|kiếm tiền nhanh|lừa đảo|tuyển ctv)", re.I), "negative", "hide_and_review"),
    ("spam", re.compile(r"(buy\s+followers|free\s+likes|check\s+my\s+bio|bit\.ly|tinyurl|click\s+link|tăng follow|mua like|quảng cáo|vay tiền)", re.I), "negative", "hide_and_review"),
    ("sensitive_harmful", re.compile(r"(self[- ]?harm|suicide|starve\s+yourself|nhịn ăn hoàn toàn|uống thuốc xổ|tự làm hại|kill\s+myself|hate\s+speech)", re.I), "negative", "escalate_urgent"),
    ("dangerous_misinformation", re.compile(r"(cure\s+cancer|guaranteed\s+lose\s+\d+\s*kg\s+in\s+[1-7]\s*days|magic\s+pill|giảm\s+\d+\s*kg\s+trong\s+[1-7]\s*ngày|chữa khỏi ung thư|thuốc giảm cân cấp tốc|spot\s+reduction\s+guaranteed)", re.I), "negative", "flag_misinformation"),
    ("medical_or_injury", re.compile(r"(pain|injury|injured|herniated|disc|pregnant|pregnancy|surgery|doctor|heart\s+condition|blood\s+pressure|diabetes|knee\s+hurt|back\s+hurt|đau\s+(đầu\s+gối|gối|lưng|khớp|vai|cổ|cổ\s+tay|ngực|cơ)|đau lưng|đau gối|chấn thương|bong gân|trật khớp|rách cơ|sưng|chóng mặt|khó thở|thoát vị|mang thai|phẫu thuật|tim mạch|huyết áp|tiểu đường|bác sĩ)", re.I), "neutral", "escalate_medical"),
    ("complaint", re.compile(r"(scam|refund|waste\s+of\s+time|fake|liar|terrible|worst|report|blocked|lỗi|tệ quá|gian lận|hoàn tiền|không hiệu quả|xóa video)", re.I), "negative", "review_manual"),
    ("negative_feedback", re.compile(r"(boring|bad\s+form|don'?t\s+like|too\s+fast|too\s+hard|not\s+good|chán|khó quá|tập sai|không thích|dở)", re.I), "negative", "review_manual"),
    ("workout_routine_request", re.compile(r"\b(routine|plan|schedule|split|beginner\s+workout|what\s+should\s+i\s+do|lịch tập|giáo án|bài tập cho người mới|tập gì mỗi ngày|full[- ]?body)\b", re.I), "neutral", "none"),
    ("exercise_technique_question", re.compile(r"(form|technique|posture|how\s+to\s+do|breathing|grip|squat\s+depth|plank\s+position|kỹ thuật|tư thế|cách tập|hít thở|xuống sâu)", re.I), "neutral", "none"),
    ("fitness_question", re.compile(r"(belly\s+fat|lose\s+weight|burn\s+fat|calories|protein|cardio|hiit|plank|squat|push[- ]?up|muscle|core|glute|giảm mỡ|giảm cân|đốt mỡ|tăng cơ|calo|đạm|bụng|đùi|eo)", re.I), "neutral", "none"),
    ("info_request", re.compile(r"(where|how\s+long|how\s+many\s+sets|reps|equipment|duration|link|app|bao nhiêu hiệp|mấy lần|ở đâu|dụng cụ|mấy phút|thời lượng)", re.I), "neutral", "none"),
    ("positive_feedback", re.compile(r"(love\s+this|great|awesome|amazing|thank|helpful|nice|fire|💪|🔥|❤️|👏|tuyệt vời|hay quá|cảm ơn|bổ ích|đỉnh|xuất sắc|thích quá)", re.I), "positive", "none"),
]

# Knowledge base snippets (evidence-based, conservative, zero unsupported medical claims)
FITNESS_KB: list[tuple[re.Pattern[str], str, str]] = [
    (
        re.compile(r"(belly\s+fat|plank.*fat|fat.*plank|giảm mỡ bụng|plank.*giảm)", re.I),
        "Plank is great for core strength, but it doesn't specifically burn belly fat. Combining full-body exercise, regular walking or cardio, and sustainable nutrition habits can help improve overall body composition.",
        "Plank rất tốt để siết khỏe cơ lõi (core), nhưng không đốt mỡ riêng vùng bụng được đâu. Kết hợp tập toàn thân, đi bộ/cardio đều đặn và ăn uống bền vững sẽ giúp cải thiện vóc dáng tổng thể nhé.",
    ),
    (
        re.compile(r"(squat|gánh đùi)", re.I),
        "For squats, keep your chest tall, weight balanced over mid-foot, and knees tracking in line with your toes. Start with slow, controlled reps before adding speed or load.",
        "Khi tập squat, giữ ngực mở, trọng tâm dồn đều giữa bàn chân và đầu gối hướng cùng chiều mũi chân. Cứ tập chậm, kiểm soát động tác trước rồi mới tăng nhịp nhé.",
    ),
    (
        re.compile(r"(push[- ]?up|hít đất|chống đẩy)", re.I),
        "If standard push-ups feel tough, wall push-ups or incline push-ups are great progressions. Keep your body in a straight line and lower with control.",
        "Nếu hít đất sàn còn nặng, bạn có thể bắt đầu bằng hít đất tường hoặc đặt tay cao hơn. Giữ thân người thẳng và hạ xuống có kiểm soát là rất ổn rồi.",
    ),
    (
        re.compile(r"(glute\s+bridge|cầu mông)", re.I),
        "For glute bridges, drive through your heels and squeeze your glutes at the top without over-arching your lower back. Pause for a second at the top for better activation.",
        "Khi tập glute bridge, nhấn gót chân và siết mông ở đỉnh động tác, tránh ưỡn lưng dưới. Giữ 1 giây ở trên cùng sẽ cảm nhận cơ rõ hơn nhé.",
    ),
    (
        re.compile(r"(how\s+many|sets|reps|duration|bao nhiêu hiệp|mấy lần|mấy phút)", re.I),
        "For beginners, 2–3 sets of 8–12 controlled reps (or 20–30 seconds per hold) with 45–60 seconds of rest is a solid starting point. Adjust based on how you feel.",
        "Với người mới, 2–3 hiệp x 8–12 lần (hoặc giữ 20–30 giây), nghỉ 45–60 giây là mức khởi đầu rất hợp lý. Bạn có thể tăng dần khi quen nhịp.",
    ),
]

TEMPLATES_EN: dict[str, list[str]] = {
    "positive_feedback": [
        "Thank you so much for the support! Glad it helped — keep showing up and stay consistent.",
        "Appreciate you watching! Small daily sessions add up fast. You've got this!",
        "Thanks a lot! Hope this routine fits nicely into your day.",
    ],
    "general_question": [
        "Great question! Consistency beats perfection — pick a comfortable pace you can repeat a few times a week.",
        "Thanks for asking! Start simple, focus on controlled movement, and build up gradually as it feels easier.",
    ],
    "fitness_question": [
        "Good question! Regular full-body movement paired with daily walking and balanced nutrition is the most sustainable way to see progress.",
        "Consistency matters most — focus on overall activity, enough sleep, and steady habits rather than quick fixes.",
    ],
    "workout_routine_request": [
        "If you're just starting out, try a simple full-body routine with squats, wall push-ups, glute bridges, and a short walk. Start with a comfortable workload and gradually increase it as you improve.",
        "A simple beginner flow: 30s bodyweight squats, 30s wall push-ups, 30s glute bridges, and 30s forearm plank (2–3 rounds). Rest whenever you need good form.",
    ],
    "exercise_technique_question": [
        "Keep the movement slow and controlled, breathe steadily (exhale on effort), and stop before form breaks down.",
        "Prioritize posture and range of motion that feels smooth — quality reps beat rushing through a set.",
    ],
    "info_request": [
        "Start with 2–3 short rounds a few times a week, no equipment needed. Take rest days so your body recovers well.",
        "Everything in this routine works at home with zero gear — scale the reps or time to match your current level.",
    ],
    "medical_or_injury": [
        "[ESCALATED — REVIEW REQUIRED] Thanks for sharing this. Because pain, injury, or medical conditions need personal evaluation, please pause movements that cause discomfort and check with a qualified healthcare professional.",
    ],
    "complaint": [
        "[REVIEW REQUIRED] Thanks for the feedback — sorry this missed the mark for you. Could you share which part wasn't clear so we can improve future videos?",
    ],
    "negative_feedback": [
        "[REVIEW REQUIRED] Appreciate the honest feedback. We'll keep working to make the cues clearer and more beginner-friendly.",
    ],
    "spam": ["[MODERATION: Hide/remove suspected spam]"],
    "scam": ["[MODERATION: Hide/remove & report suspected scam]"],
    "dangerous_misinformation": ["[MODERATION: Review & do not endorse extreme/unsafe claims]"],
    "sensitive_harmful": ["[ESCALATED URGENT: Human review required immediately]"],
}

TEMPLATES_VI: dict[str, list[str]] = {
    "positive_feedback": [
        "Cảm ơn bạn đã ủng hộ! Tập đều đặn mỗi ngày một chút là thấy thay đổi ngay, cố lên nhé.",
        "Rất vui vì video hữu ích với bạn! Chúc bạn giữ được nhịp tập đều đặn nhé.",
        "Cảm ơn bạn nhiều! Hẹn gặp bạn ở bài tập tiếp theo.",
    ],
    "general_question": [
        "Câu hỏi hay quá! Cứ bắt đầu nhẹ nhàng, ưu tiên duy trì đều đặn vài buổi mỗi tuần trước nhé.",
        "Cảm ơn bạn đã hỏi! Bạn cứ chọn nhịp tập vừa sức, tập quen rồi mới tăng dần độ khó.",
    ],
    "fitness_question": [
        "Câu hỏi rất thực tế! Kết hợp vận động toàn thân, đi bộ hằng ngày và ăn uống cân bằng là hướng bền vững nhất để cải thiện vóc dáng.",
        "Quan trọng nhất vẫn là duy trì đều đặn, ngủ đủ và ăn uống ổn định thay vì tìm cách giảm cấp tốc nhé.",
    ],
    "workout_routine_request": [
        "Nếu mới bắt đầu, bạn có thể thử lịch toàn thân đơn giản: squat, hít đất tường, glute bridge và đi bộ nhẹ. Bắt đầu vừa sức rồi tăng dần khi khỏe hơn nhé.",
        "Gợi ý bài tập cho người mới tại nhà: 30s squat, 30s hít đất tường, 30s glute bridge, 30s plank (2–3 vòng), nghỉ thoải mái giữa các hiệp.",
    ],
    "exercise_technique_question": [
        "Bạn cứ tập chậm rãi, kiểm soát tư thế và hít thở đều (thở ra lúc dùng lực), ưu tiên đúng kỹ thuật trước tốc độ nhé.",
        "Ưu tiên đúng form và biên độ thoải mái với cơ thể — ít lần nhưng chuẩn sẽ hiệu quả và an toàn hơn.",
    ],
    "info_request": [
        "Bài này tập ngay tại nhà không cần dụng cụ, người mới chỉ cần 2–3 vòng ngắn mỗi buổi là ổn.",
        "Bạn có thể tự chỉnh số lần lặp hoặc thời gian giữ cho vừa sức hiện tại nhé.",
    ],
    "medical_or_injury": [
        "[CẦN DUYỆT — Y TẾ/CHẤN THƯƠNG] Cảm ơn bạn đã chia sẻ. Với các vấn đề đau, chấn thương hoặc bệnh lý, bạn nên tạm dừng động tác gây khó chịu và hỏi ý kiến bác sĩ/chuyên gia vật lý trị liệu trước nhé.",
    ],
    "complaint": [
        "[CẦN DUYỆT] Cảm ơn bạn đã góp ý, xin lỗi vì trải nghiệm chưa tốt. Bạn cho mình biết phần nào chưa ổn để cải thiện video sau nhé.",
    ],
    "negative_feedback": [
        "[CẦN DUYỆT] Cảm ơn bạn đã nhận xét thẳng thắn. Bên mình sẽ chú ý hướng dẫn kỹ và dễ theo dõi hơn ở các bài tới.",
    ],
    "spam": ["[ĐỀ XUẤT KIỂM DUYỆT: Ẩn/xóa bình luận nghi spam]"],
    "scam": ["[ĐỀ XUẤT KIỂM DUYỆT: Ẩn/xóa và báo cáo nghi lừa đảo]"],
    "dangerous_misinformation": ["[ĐỀ XUẤT KIỂM DUYỆT: Xem xét thông tin sai lệch nguy hiểm]"],
    "sensitive_harmful": ["[KHẨN CẤP: Cần admin xem xét ngay]"],
}


class ReplyEngine:
    """Classifies audience comments and produces concise, contextual VI/EN replies."""

    def detect_language(self, text: str) -> str:
        return "vi" if VI_HINT_RE.search(text or "") else "en"

    def classify(self, text: str) -> dict[str, Any]:
        raw = (text or "").strip()
        lang = self.detect_language(raw)
        for category, rx, sentiment, mod_action in CATEGORY_RULES:
            if rx.search(raw):
                return {
                    "category": category,
                    "sentiment": sentiment,
                    "moderation_action": mod_action,
                    "language": lang,
                    "escalated": category in ESCALATED_CATEGORIES,
                }
        return {
            "category": "general_question",
            "sentiment": "neutral",
            "moderation_action": "none",
            "language": lang,
            "escalated": False,
        }

    def generate_reply(
        self,
        comment_text: str,
        *,
        post_context: str = "",
        language: str = "auto",
        avoid_hashes: set[str] | None = None,
        variant_seed: int = 0,
    ) -> dict[str, Any]:
        info = self.classify(comment_text)
        lang = info["language"] if language == "auto" else language
        if lang not in ("vi", "en"):
            lang = "en"
        category = info["category"]
        avoid = avoid_hashes or set()

        # Prioritize specific Fitness KB answers BEFORE rotating generic templates
        kb_candidates: list[str] = []
        if not info["escalated"]:
            for rx, en_ans, vi_ans in FITNESS_KB:
                if rx.search(comment_text or "") or (post_context and category == "info_request" and rx.search(post_context)):
                    kb_candidates.append(vi_ans if lang == "vi" else en_ans)

        bank = TEMPLATES_VI if lang == "vi" else TEMPLATES_EN
        generic_candidates = list(bank.get(category) or bank["general_question"])
        n_gen = len(generic_candidates)
        rotated_generic = [generic_candidates[(variant_seed + i) % n_gen] for i in range(n_gen)]
        candidates = kb_candidates + rotated_generic

        picked = candidates[0]
        for c in candidates:
            if text_fingerprint(c) not in avoid:
                picked = c
                break

        return {
            **info,
            "language": lang,
            "reply_text": picked,
            "reply_hash": text_fingerprint(picked),
        }

    def generate_community_comment(
        self,
        post_title: str,
        post_body: str = "",
        language: str = "auto",
        variant_seed: int = 0,
    ) -> dict[str, Any]:
        combined = f"{post_title} {post_body}".strip()
        lang = self.detect_language(combined) if language == "auto" else language
        if lang not in ("vi", "en"):
            lang = "en"
        res = self.generate_reply(combined, language=lang, variant_seed=variant_seed)
        draft = res["reply_text"]
        if res["escalated"]:
            # Never auto-draft promotional replies on risky/medical/spam posts
            return {"language": lang, "comment_draft": "", "quality_score": 0.0, "skip_reason": res["category"]}
        quality = 8.0
        if len(combined) >= 40:
            quality += 0.5
        if len(draft) >= 60:
            quality += 0.5
        if any(rx.search(combined) for rx, _, _ in FITNESS_KB):
            quality += 1.0
        return {
            "language": lang,
            "comment_draft": draft,
            "quality_score": min(10.0, quality),
            "skip_reason": "",
        }

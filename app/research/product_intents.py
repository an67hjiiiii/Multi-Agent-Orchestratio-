from __future__ import annotations

import re
import unicodedata


_INTENT_RESPONSES = {
    "greeting": {
        "hi",
        "hello",
        "xin chao",
        "chao",
        "chao ban",
    },
    "thanks": {"thanks", "thank you", "cam on", "cam on ban"},
    "identity": {"ban la ai"},
    "capabilities": {"ban lam duoc gi", "toi co the hoi gi"},
}

_RESPONSES = {
    "greeting": (
        "Chào bạn! Tôi là trợ lý kỹ thuật CAP1_AI. Bạn có thể tải tài liệu vào "
        "Knowledge và đặt câu hỏi hoặc yêu cầu phân tích về kiến trúc/API, cơ sở "
        "dữ liệu và bảo mật."
    ),
    "thanks": "Rất vui được hỗ trợ. Bạn có thể hỏi về nội dung trong các tài liệu đã tải lên.",
    "identity": (
        "Tôi là trợ lý kỹ thuật CAP1_AI. Tôi trả lời câu hỏi về tài liệu bạn cung cấp "
        "và sẽ báo rõ khi nguồn hiện có không hỗ trợ kết luận."
    ),
    "capabilities": (
        "Bạn có thể tải tài liệu vào Knowledge, hỏi về nội dung trong nguồn hoặc yêu "
        "cầu phân tích kiến trúc, API, cơ sở dữ liệu và bảo mật. Với thông tin không "
        "có trong nguồn, tôi sẽ báo không tìm thấy evidence."
    ),
}


def _normalize_intent_text(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value.casefold().replace("đ", "d"))
    without_marks = "".join(char for char in folded if not unicodedata.combining(char))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", without_marks).split())


def product_help_response(message: str) -> tuple[str, str] | None:
    """Return a deterministic response for a small exact set of product intents."""

    normalized = _normalize_intent_text(message)
    for intent, phrases in _INTENT_RESPONSES.items():
        if normalized in phrases:
            return intent, _RESPONSES[intent]
    return None

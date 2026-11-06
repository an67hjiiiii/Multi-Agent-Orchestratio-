from app.research.product_intents import product_help_response


def test_small_product_greeting_and_help_intents_are_deterministic():
    assert product_help_response("hi") is not None
    assert product_help_response("Xin chào!")[0] == "greeting"
    assert product_help_response("Cảm ơn.")[0] == "thanks"
    assert product_help_response("Bạn là ai?")[0] == "identity"
    assert product_help_response("Tôi có thể hỏi gì?")[0] == "capabilities"


def test_project_factual_question_is_not_treated_as_product_help():
    assert product_help_response("What database is authoritative for product state?") is None
    assert product_help_response("hi, what database does this project use?") is None

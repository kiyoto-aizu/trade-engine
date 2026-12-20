import pytest

from src.domain.swing.order_models import OrderType
from src.domain.swing.order_reject_reasons import RejectCategory, classify_rejection
from src.domain.swing.order_type_mapping import InquiryOrderType, inquiry_order_type


@pytest.mark.parametrize(
    ("order_type", "inquiry_type"),
    [
        (OrderType.LIMIT, InquiryOrderType.REGULAR),
        (OrderType.OPEN_LIMIT_MORNING, InquiryOrderType.OPEN),
        (OrderType.CLOSE_MORNING, InquiryOrderType.CLOSE),
        (OrderType.CLOSE_AFTERNOON, InquiryOrderType.CLOSE),
        (OrderType.FUNARI_MORNING, InquiryOrderType.FUNARI),
        (OrderType.FUNARI_AFTERNOON, InquiryOrderType.FUNARI),
    ],
)
def test_order_type_mapping(order_type, inquiry_type):
    assert inquiry_order_type(order_type) is inquiry_type


def test_unknown_rejection_is_not_quantity_shortage():
    assert classify_rejection(-1) is RejectCategory.OTHER

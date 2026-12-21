"""送信時の執行条件と注文照会の OrdType の対応。"""

from enum import IntEnum

from src.domain.swing.order_models import OrderType


class InquiryOrderType(IntEnum):
    REGULAR = 1
    OPEN = 2
    CLOSE = 3
    FUNARI = 4


_INQUIRY_TYPES = {
    OrderType.LIMIT: InquiryOrderType.REGULAR,
    OrderType.OPEN_LIMIT_MORNING: InquiryOrderType.OPEN,
    OrderType.CLOSE_MORNING: InquiryOrderType.CLOSE,
    OrderType.CLOSE_AFTERNOON: InquiryOrderType.CLOSE,
    OrderType.FUNARI_MORNING: InquiryOrderType.FUNARI,
    OrderType.FUNARI_AFTERNOON: InquiryOrderType.FUNARI,
}


def inquiry_order_type(order_type: OrderType) -> InquiryOrderType:
    return _INQUIRY_TYPES[order_type]

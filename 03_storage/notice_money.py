"""금액 표현과 단위를 해석해 비교 가능한 값으로 바꿉니다."""
import re
from decimal import Decimal

# 금액 표현을 단위별로 해석
def _amount_group(part):
    if not part:
        return Decimal(0)
    if re.fullmatch(r"\d+(?:\.\d+)?", part):
        return Decimal(part)
    m = re.fullmatch(r"(?:(\d*)천)?(?:(\d*)백)?(?:(\d*)십)?(\d*)", part)
    if not m:
        raise ValueError("금액 단위를 확인해 주세요.")
    return Decimal(
        sum(
            int(v or 1) * scale
            for v, scale in zip(m.groups()[:3], (1000, 100, 10))
            if v is not None
        )
        + int(m[4] or 0)
    )

# 표시된 금액을 원 단위로 환산
def amount_won(text):
    text = re.sub(r"\s+", "", str(text or ""))
    if (
        len(text) > 35
        or not re.fullmatch(r"\d[\d,.천백십억만]*원?", text)
        or not re.search(r"[억만]|원$", text)
    ):
        raise ValueError("금액 단위를 함께 적어 주세요. 예) 월세 30만원 이하")
    for number in re.findall(r"[\d,]+", text):
        if "," in number and not re.fullmatch(r"\d{1,3}(?:,\d{3})+", number):
            raise ValueError("금액의 쉼표 위치를 확인해 주세요.")
    if text.count("억") > 1 or text.count("만") > 1 or re.search(r"만.*억", text):
        raise ValueError("금액 단위 순서를 확인해 주세요.")
    remaining = text.replace(",", "").rstrip("원")
    value = Decimal(0)
    for symbol, factor in (("억", 100_000_000), ("만", 10_000)):
        if symbol in remaining:
            part, remaining = remaining.split(symbol, 1)
            value += _amount_group(part) * factor
    value += _amount_group(remaining)
    if value != value.to_integral_value() or value > 10**14:
        raise ValueError("1원 단위의 금액인지 확인해 주세요.")
    return int(value)

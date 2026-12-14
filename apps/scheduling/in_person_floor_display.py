"""대면 예약의 화면 표시명. 장소값과 정원 계산에는 쓰지 않는다."""

from apps.counseling.models import CounselingMethod
from apps.scheduling.models import InPersonFloorLabel

_LEGACY_DISPLAY = {
    InPersonFloorLabel.FLOOR_1: "구로 1층",
    InPersonFloorLabel.B1: "구로 B1",
}


def normalize_place_display_text(raw) -> str:
    """앞뒤 공백과 줄바꿈만 정리한다. 기존 코드값은 표시 문구로 바꾼다."""
    text = (raw or "").replace("\r", " ").replace("\n", " ").strip()
    return _LEGACY_DISPLAY.get(text, text)


def in_person_place_display_name(appointment) -> str:
    """대면 예약의 관리자 표시명. 비어 있으면 실제 장소 문구를 쓴다."""
    if appointment is None:
        return ""
    case = getattr(appointment, "case", None)
    if getattr(case, "counseling_method", "") != CounselingMethod.IN_PERSON:
        return ""
    return normalize_place_display_text(getattr(appointment, "in_person_floor_label", ""))

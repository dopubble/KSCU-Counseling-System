"""구로 대면 예약의 화면 표시용 층 이름. 장소값과 정원 계산에는 쓰지 않는다."""

from apps.counseling.models import CounselingMethod
from apps.scheduling.constants import IN_PERSON_CAMPUS_GURO
from apps.scheduling.in_person_room_capacity import normalize_in_person_campus
from apps.scheduling.models import InPersonFloorLabel


def guro_in_person_floor_marker(appointment) -> str:
    """현재 구로 대면 예약에 설정된 1층 또는 B1. 아니면 빈 문자열."""

    if appointment is None:
        return ""
    case = getattr(appointment, "case", None)
    if getattr(case, "counseling_method", "") != CounselingMethod.IN_PERSON:
        return ""
    if normalize_in_person_campus(getattr(appointment, "in_person_campus", "")) != IN_PERSON_CAMPUS_GURO:
        return ""
    raw = (getattr(appointment, "in_person_floor_label", "") or "").strip()
    if raw == InPersonFloorLabel.FLOOR_1:
        return "1층"
    if raw == InPersonFloorLabel.B1:
        return "B1"
    return ""

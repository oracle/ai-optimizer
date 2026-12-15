from enum import Enum

class TimeToLiveAnchor(str, Enum):
    CREATED_AT = "created_at"
    TIMESTAMP = "timestamp"

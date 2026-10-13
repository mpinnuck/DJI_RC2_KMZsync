from datetime import datetime

from services.mtp_date_normalizer import normalize_mtp_modify_date


def format_display_datetime(dt: datetime) -> str:
    return dt.strftime("%d/%m/%Y %H:%M:%S")


def mtp_join(path: str, name: str) -> str:
    prefix = path.strip()
    separator = "" if prefix.endswith("|") else "|"
    return f"{prefix}{separator}{name}"

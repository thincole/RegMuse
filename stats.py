"""Thong ke chi tiet theo ngay tu du lieu cuc bo (acc_da_tao.txt & gmail_* / *_expired.txt)."""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field

from config import Config
from gmail94 import parse_gmail94_line
from otpcodesms import parse_otpcodesms_line
from shopmailmmo import parse_shopmailmmo_line


@dataclass
class _LegacyRental:
    email: str
    expires_at: int = 0
    created_at: int = 0


def _parse_legacy_otpgmail_line(raw: str) -> _LegacyRental | None:
    parts = [p.strip() for p in (raw or "").split("|")]
    if len(parts) < 2 or "@" not in parts[0]:
        return None
    exp = 0
    if len(parts) >= 6 and parts[5].isdigit():
        exp = int(parts[5])
    return _LegacyRental(email=parts[0].lower(), expires_at=exp)


def _parse_legacy_otpaptm_line(raw: str) -> _LegacyRental | None:
    parts = [p.strip() for p in (raw or "").split("|")]
    if len(parts) < 3 or "@" not in parts[0] or parts[1].lower() != "otpaptm":
        return None
    ts = int(parts[3]) if (len(parts) >= 4 and parts[3].isdigit()) else 0
    return _LegacyRental(email=parts[0].lower(), created_at=ts)

_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")

DEFAULT_UNIT_PRICES: dict[str, int] = {
    "shopmailmmo": 500,
    "gmail94": 550,
    "otpaptm": 300,
    "otpgmail": 1150,
    "otpgmail_icloud": 350,
    "otpcodesms": 1000,
}

_REFUND_MARKERS = (
    "hoàn tiền",
    "hoan tien",
    "bị hủy",
    "bị huỷ",
    "bi huy",
    "tự hủy",
    "tu huy",
    "refund",
    "cancel",
    "ordertimeout",
    "order timeout",
)


@dataclass
class DailyStatRow:
    date: str
    is_today: bool = False
    acc_reg: int = 0
    rented: int = 0
    refunded: int = 0
    spent_vnd: int = 0
    videos: int | None = None
    by_provider: dict[str, int] = field(default_factory=dict)

    @property
    def acc_per_mail(self) -> float:
        return (self.acc_reg / self.rented) if self.rented > 0 else 0.0

    @property
    def avg_per_acc(self) -> int:
        return int(round(self.spent_vnd / self.acc_reg)) if self.acc_reg > 0 else 0


@dataclass
class _RentalRecord:
    provider: str
    email: str
    date: str
    refunded: bool
    unit_price: int


def fmt_int_vn(value: int) -> str:
    """Dinh dang so nguyen kieu Viet Nam dung dau cham ngan cach hang nghin (VD: 3.020)."""
    return f"{int(value):,}".replace(",", ".")


def fmt_vnd(value: int) -> str:
    return f"{fmt_int_vn(value)}đ"


def _ts_to_date(ts: int) -> str:
    if not ts or int(ts) <= 0:
        return ""
    try:
        return time.strftime("%Y-%m-%d", time.localtime(int(ts)))
    except Exception:
        return ""


def _archive_date_and_reason(raw_line: str) -> tuple[str, str]:
    if "#" not in raw_line:
        return "", ""
    tail = raw_line.split("#", 1)[1].strip()
    m = _DATE_RE.search(tail)
    arch_date = m.group(1) if m else ""
    reason = tail.split("|", 1)[-1].strip() if "|" in tail else tail
    return arch_date, reason


def _is_refunded_reason(reason: str) -> bool:
    low = (reason or "").strip().lower()
    if not low:
        return False
    return any(k in low for k in _REFUND_MARKERS)


def _unit_price_for(provider: str, email: str, prices: dict[str, int]) -> int:
    if provider == "otpgmail" and (email or "").lower().endswith("@icloud.com"):
        return int(prices.get("otpgmail_icloud", DEFAULT_UNIT_PRICES["otpgmail_icloud"]))
    return int(prices.get(provider, DEFAULT_UNIT_PRICES.get(provider, 0)))


def _load_provider_rentals(
    cfg: Config,
    provider: str,
    active_rel: str,
    expired_rel: str,
    parser,
    ts_extractor,
    prices: dict[str, int],
) -> list[_RentalRecord]:
    records: dict[str, _RentalRecord] = {}
    for is_expired_file, rel in ((False, active_rel), (True, expired_rel)):
        path = cfg.abs(rel)
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                lines = fh.readlines()
        except Exception:
            continue
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            arch_date, reason = _archive_date_and_reason(line) if is_expired_file else ("", "")
            payload = line.split("#", 1)[0].strip() if "#" in line else line
            acc = parser(payload)
            if acc is None:
                continue
            email = str(getattr(acc, "email", "") or "").strip().lower()
            if not email:
                continue
            ts = ts_extractor(acc)
            day = _ts_to_date(ts) or arch_date
            if not day:
                continue
            refunded = is_expired_file and _is_refunded_reason(reason)
            prev = records.get(email)
            if prev is None:
                records[email] = _RentalRecord(
                    provider=provider,
                    email=email,
                    date=day,
                    refunded=refunded,
                    unit_price=_unit_price_for(provider, email, prices),
                )
            else:
                # Giu moc ngay som nhat & cong nhan trang thai hoan/huy neu co o file expired
                if day < prev.date:
                    prev.date = day
                if refunded:
                    prev.refunded = True
    return list(records.values())


def _load_acc_created_by_day(cfg: Config) -> dict[str, int]:
    path = cfg.abs(cfg.created_file)
    counts: dict[str, int] = {}
    if not path or not os.path.isfile(path):
        return counts
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "|" not in line:
                    continue
                parts = [p.strip() for p in line.split("|")]
                if len(parts) < 4 or "@" not in parts[0]:
                    continue
                m = _DATE_RE.search(parts[3])
                if m:
                    day = m.group(1)
                    counts[day] = counts.get(day, 0) + 1
    except Exception:
        pass
    return counts


def compute_daily_stats(
    cfg: Config,
    provider_filter: str = "all",
    max_days: int = 0,
    unit_prices: dict[str, int] | None = None,
) -> tuple[list[DailyStatRow], DailyStatRow]:
    """Tong hop thong ke theo ngay (moi nhat o tren) va dong tong cong."""
    prices = dict(DEFAULT_UNIT_PRICES)
    if unit_prices:
        for k, v in unit_prices.items():
            try:
                prices[k] = max(0, int(v))
            except (TypeError, ValueError):
                pass

    prov = (provider_filter or "all").strip().lower()
    today_str = time.strftime("%Y-%m-%d")

    acc_by_day = _load_acc_created_by_day(cfg)
    providers_spec = [
        ("shopmailmmo", cfg.shopmailmmo_gmail_file, "shopmailmmo_expired.txt", parse_shopmailmmo_line, lambda a: int(getattr(a, "created_at", 0) or 0)),
        ("gmail94", cfg.gmail94_gmail_file, "gmail94_expired.txt", parse_gmail94_line, lambda a: int(getattr(a, "created_at", 0) or 0)),
        ("otpgmail", "gmail_otpgmail.txt", "otpgmail_expired.txt", _parse_legacy_otpgmail_line, lambda a: max(0, int(getattr(a, "expires_at", 0) or 0) - 86400) if int(getattr(a, "expires_at", 0) or 0) > 86400 else 0),
        ("otpaptm", "gmail_otpaptm.txt", "otpaptm_expired.txt", _parse_legacy_otpaptm_line, lambda a: int(getattr(a, "created_at", 0) or 0)),
        ("otpcodesms", cfg.otpcodesms_gmail_file, "otpcodesms_expired.txt", parse_otpcodesms_line, lambda a: int(getattr(a, "created_at", 0) or 0)),
    ]

    all_rentals: list[_RentalRecord] = []
    for name, active_rel, expired_rel, parser, ts_fn in providers_spec:
        if prov != "all" and prov != name:
            continue
        all_rentals.extend(_load_provider_rentals(cfg, name, active_rel, expired_rel, parser, ts_fn, prices))

    by_day: dict[str, DailyStatRow] = {}

    def _row(day: str) -> DailyStatRow:
        r = by_day.get(day)
        if r is None:
            r = DailyStatRow(date=day, is_today=(day == today_str))
            by_day[day] = r
        return r

    for day, cnt in acc_by_day.items():
        _row(day).acc_reg += cnt

    for rec in all_rentals:
        row = _row(rec.date)
        row.rented += 1
        row.by_provider[rec.provider] = row.by_provider.get(rec.provider, 0) + 1
        if rec.refunded:
            row.refunded += 1
        else:
            row.spent_vnd += rec.unit_price

    rows = sorted(by_day.values(), key=lambda r: r.date, reverse=True)
    if max_days and max_days > 0:
        rows = rows[: int(max_days)]

    totals = DailyStatRow(date="Tổng")
    for r in rows:
        totals.acc_reg += r.acc_reg
        totals.rented += r.rented
        totals.refunded += r.refunded
        totals.spent_vnd += r.spent_vnd
        for pk, pv in r.by_provider.items():
            totals.by_provider[pk] = totals.by_provider.get(pk, 0) + pv
    return rows, totals

"""Sinh ten tieng Anh va ngay sinh hop le (nam sinh < 1990)."""
from __future__ import annotations

import datetime
import random

FIRST_NAMES = [
    "Dean", "Heath", "Owen", "Miles", "Grant", "Blake", "Reid", "Cole", "Chase", "Bryce",
    "Logan", "Wyatt", "Hunter", "Mason", "Tyler", "Cody", "Derek", "Trevor", "Shawn", "Craig",
    "Neil", "Kirk", "Ross", "Trent", "Vince", "Curtis", "Preston", "Warren", "Darren", "Lance",
    "Claire", "Nora", "Elena", "Maya", "Iris", "Lydia", "Paige", "Quinn", "Sienna", "Vera",
    "Kara", "Leah", "Nadia", "Ruth", "Tessa", "Wendy", "Yvonne", "Bianca", "Daphne", "Fiona",
    "Gordon", "Harvey", "Jasper", "Keith", "Lionel", "Milton", "Norman", "Oscar", "Percy", "Roger",
]

LAST_NAMES = [
    "Heath", "Brooks", "Carter", "Dawson", "Ellis", "Foster", "Gibson", "Harper", "Ingram", "Jensen",
    "Keller", "Lawson", "Mercer", "Nolan", "Osborne", "Palmer", "Quincy", "Reeves", "Sutton", "Tucker",
    "Vaughn", "Walsh", "Yates", "Zimmerman", "Bennett", "Callahan", "Dalton", "Emerson", "Fleming", "Graham",
    "Holloway", "Iverson", "Jefferson", "Kingsley", "Lambert", "Monroe", "Newman", "Oakley", "Parker", "Rowan",
    "Sinclair", "Thornton", "Underwood", "Vance", "Whitaker", "Yarrow", "Ashford", "Barlow", "Conrad", "Draper",
    "Everett", "Fairbanks", "Gale", "Hadley", "Irwin", "Jarvis", "Kendall", "Lockhart", "Marlow", "Norwood",
]


def random_name() -> tuple[str, str]:
    return random.choice(FIRST_NAMES), random.choice(LAST_NAMES)


def random_dob(min_year: int = 1974, max_year: int = 1989) -> tuple[int, int, int]:
    """Tra ve (ngay, thang, nam), nam luon nho hon 1990."""
    year = random.randint(min_year, max_year)
    month = random.randint(1, 12)
    day = random.randint(1, 28)
    return day, month, year


def dob_parts(dob: tuple[int, int, int]) -> tuple[int, int, int]:
    day, month, year = dob
    return day, month, year


def month_label(month: int) -> str:
    return f"Tháng {month}"


def dob_text(dob: tuple[int, int, int]) -> str:
    day, month, year = dob
    return f"{day:02d}/{month:02d}/{year}"


def is_adult(dob: tuple[int, int, int], years: int = 18) -> bool:
    day, month, year = dob
    today = datetime.date.today()
    return datetime.date(year, month, day) <= today.replace(year=today.year - years)

"""Create a login for every roll number in the cohort.

    python db/seed_students.py --dry-run     show what would be added, change nothing
    python db/seed_students.py               add the missing accounts

Safe to re-run and safe on a live database: it only INSERTs, skips any roll
number or email that already exists, and never touches existing rows,
rooms, allocations or sessions (unlike db/seed.py, which truncates).

Each new account gets the default password, a placeholder name and a
placeholder email. The student replaces all three in the profile step on
first sign-in (profile_completed defaults to false, once migration 0004
is applied).
"""

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "code"))

import psycopg  # noqa: E402

from hostelswap.auth import DEFAULT_PASSWORD, hash_password  # noqa: E402
from seed import resolve_dsn  # noqa: E402

# (roll-number prefix, first serial, last serial, serial width)
RANGES = [
    ("102403", 1, 1198, 4),
    ("1024090", 1, 250, 3),
    ("1024150", 1, 480, 3),
    ("1024240", 1, 420, 3),
    ("1024170", 1, 580, 3),
]


def roll_numbers() -> list[str]:
    return [
        f"{prefix}{n:0{width}d}"
        for prefix, first, last, width in RANGES
        for n in range(first, last + 1)
    ]


def main() -> int:
    dry_run = "--dry-run" in sys.argv[1:]
    dsn = resolve_dsn()
    if not dsn:
        print("DATABASE_URL is not set.", file=sys.stderr)
        return 1

    rolls = roll_numbers()
    assert len(rolls) == len(set(rolls)) and all(len(r) == 10 for r in rolls)

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("select roll_no from students where roll_no = any(%s)", (rolls,))
        existing = {r for (r,) in cur.fetchall()}
        missing = [r for r in rolls if r not in existing]
        print(f"{len(rolls)} roll numbers in range, {len(existing)} already exist, "
              f"{len(missing)} to add")
        if dry_run or not missing:
            return 0

        # One hash for the batch: hashing is deliberately slow, and every
        # account starts with the same published password anyway.
        password_hash = hash_password(DEFAULT_PASSWORD)
        cur.executemany(
            """
            insert into students (roll_no, name, email, password_hash, role)
            values (%s, %s, %s, %s, 'student')
            on conflict do nothing
            """,
            [(r, f"Student {r}", f"{r}@thapar.edu", password_hash) for r in missing],
        )
        conn.commit()

        cur.execute("select count(*) from students where roll_no = any(%s)", (rolls,))
        print(f"done: {cur.fetchone()[0]} of {len(rolls)} roll numbers now have an account")
    return 0


if __name__ == "__main__":
    sys.exit(main())

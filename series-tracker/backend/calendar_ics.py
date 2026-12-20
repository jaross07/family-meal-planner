"""RFC 5545 feed of wanted releases: upcoming books plus those released in the last 90 days."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import aiosqlite

PAST_DAYS = 90


def _escape(text: str) -> str:
    return (text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\\n").replace("\n", "\\n"))


def _fold(line: str) -> str:
    """Fold content lines at 75 octets (continuation lines start with one space)."""
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    parts: list[str] = []
    current = b""
    for ch in line:
        enc = ch.encode("utf-8")
        limit = 75 if not parts else 74
        if len(current) + len(enc) > limit:
            parts.append(current.decode("utf-8"))
            current = b""
        current += enc
    parts.append(current.decode("utf-8"))
    return "\r\n ".join(parts)


async def build_calendar(conn: aiosqlite.Connection, today: date) -> str:
    cursor = await conn.execute(
        """
        SELECT id, title, series_title, wanted_sequence AS sequence, author_name, release_date, release_status
        FROM v_missing_books
        WHERE release_status IN ('upcoming', 'released') AND release_date IS NOT NULL AND release_date >= ?
        ORDER BY release_date
        """,
        ((today - timedelta(days=PAST_DAYS)).isoformat(),),
    )
    rows = await cursor.fetchall()
    await cursor.close()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//family-meal-planner//series-tracker//EN",
        "CALSCALE:GREGORIAN",
        "X-WR-CALNAME:Audiobook releases",
    ]
    for row in rows:
        day = date.fromisoformat(row["release_date"])
        label = row["title"]
        if row["series_title"]:
            label += f" ({row['series_title']}{' #' + row['sequence'] if row['sequence'] else ''})"
        elif row["author_name"]:
            label += f" by {row['author_name']}"  # a followed author's book outside any series
        lines += [
            "BEGIN:VEVENT",
            f"UID:{row['id']}@series-tracker",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{day.strftime('%Y%m%d')}",
            f"DTEND;VALUE=DATE:{(day + timedelta(days=1)).strftime('%Y%m%d')}",
            f"SUMMARY:{_escape(label)}",
            f"DESCRIPTION:{_escape('by ' + (row['author_name'] or 'unknown author'))}",
            "TRANSP:TRANSPARENT",
            "END:VEVENT",
        ]
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"

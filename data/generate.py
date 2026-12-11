"""Regenera la instantánea ficticia de Umbral con Python 3.11 o posterior."""

import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path


HERE = Path(__file__).resolve().parent
UTC = timezone.utc
AS_OF = datetime(2026, 3, 1, tzinfo=UTC)
MATURE_ACCOUNTS = {"web": 400, "ios": 100, "android": 20}
TRIAL_DAYS = timedelta(days=7)
LEGACY_ONLY = {1, 2, 3, 6, 7, 8}


def timestamp(value: datetime) -> str:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def write_csv(name: str, fields: tuple[str, ...], records: list[tuple]) -> None:
    with (HERE / name).open("w", encoding="utf-8", newline="") as target:
        writer = csv.writer(target, lineterminator="\n")
        writer.writerow(fields)
        writer.writerows(records)


def generate() -> None:
    accounts = []
    deliveries = []

    def event(account_id, suffix, when, name, actor="human", retry=False):
        event_id = f"evt-{account_id[4:]}-{suffix}"
        payload = (event_id, account_id, timestamp(when), name, actor)
        deliveries.append((f"msg-{len(deliveries) + 1:05d}", *payload))
        if retry:
            deliveries.append((f"msg-{len(deliveries) + 1:05d}", *payload))

    for platform, mature_count in MATURE_ACCOUNTS.items():
        for number in range(1, mature_count + 5):
            account = f"acc-{platform}-{number:03d}"
            mature = number <= mature_count
            if mature:
                offset_days = 9 + (number * 7 + len(platform)) % 48
                signup = AS_OF - timedelta(days=offset_days, hours=number % 18)
            else:
                signup = AS_OF - timedelta(days=number - mature_count)
            if platform == "web" and number == mature_count:
                signup = AS_OF - TRIAL_DAYS
            accounts.append((account, platform, timestamp(signup)))
            event(account, "start", signup, "workspace_created")
            event(account, "view", signup + timedelta(minutes=20), "editor_opened")

            if not mature:
                event(account, "publish", signup + timedelta(hours=4), "report_published")
                continue
            if number % 5 in {1, 2, 3}:
                delay = timedelta(hours=2 + (number * 13) % 125)
                if platform == "web" and number == 1:
                    delay = timedelta()
                elif platform == "web" and number == 2:
                    delay = TRIAL_DAYS - timedelta(seconds=1)
                name = (
                    "report_shared_v1"
                    if platform == "android" and number in LEGACY_ONLY
                    else "report_published"
                )
                actor = "automation" if platform in {"web", "ios"} and number == 3 else "human"
                event(account, "publish", signup + delay, name, actor, retry=number % 17 == 1)
                if platform == "android" and number == 16:
                    event(account, "legacy", signup + timedelta(days=1), "report_shared_v1")
                if number % 27 == 1:
                    event(account, "repeat", signup + timedelta(days=6), name, actor)
            elif number % 10 == 4:
                event(account, "late", signup + TRIAL_DAYS, "report_published")
            elif number % 10 == 5:
                event(account, "import", signup - timedelta(minutes=5), "report_published")

    write_csv("accounts.csv", ("account_id", "platform", "signup_at"), accounts)
    write_csv("events.csv", ("delivery_id", "event_id", "account_id", "event_at", "event_name", "actor_type"), deliveries)


if __name__ == "__main__":
    generate()

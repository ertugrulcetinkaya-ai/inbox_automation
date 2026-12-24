"""Run the real digest commands end to end on a synthetic inbox, without sending.

The scheduled 08:00 run, the reminder scan and the Telegram commands go through
their production entry points. Only the network edges are replaced: Gmail API
calls return synthetic messages and Telegram HTTP calls are recorded. MIME and
ICS parsing, sync, caches, state files and rendering are real.

The current working tree is copied into a throwaway directory and run there, so
real caches, state files and logs are not touched. The child process gets an
empty HOME, fake credentials, a fixed clock, and cannot open connections.

    .venv/bin/python scripts/verify_digest.py                # all checks
    .venv/bin/python scripts/verify_digest.py --check hafta  # one check

Expected texts are worked out by hand from the inbox below. When a digest
changes on purpose, update them by hand too; never paste the program's output.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import io
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo


PROJECT_ROOT = Path(__file__).resolve().parents[1]
COPIED = ("mail_digest", "scripts", "main.py", "telegram_listener.py")
PASSED_ENV = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR")
ACCOUNT = "user@example.com"
CHAT_ID = "1000"
TOKEN = "synthetic-token"
MORNING = datetime(2026, 8, 12, 8, 0)  # Wednesday, Europe/Istanbul
PRIVATE_BODY = "GIZLI-GOVDE"  # in every body; must reach neither messages nor logs


# ------------------------------------------------------------- synthetic inbox

def _encoded(text):
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


def _message(message_id, subject, received, body="", calendar="", labels=("INBOX",)):
    parts = [{"mimeType": "text/plain", "body": {"data": _encoded(f"{body}\n{PRIVATE_BODY}")}}]
    if calendar:
        parts.append({
            "mimeType": "text/calendar",
            "filename": "invite.ics",
            "body": {"data": _encoded(calendar)},
        })
    received = received.replace(tzinfo=ZoneInfo("Europe/Istanbul"))
    return {
        "id": message_id,
        "threadId": f"thread-{message_id}",
        "labelIds": list(labels),
        "internalDate": str(int(received.timestamp() * 1000)),
        "payload": {
            "mimeType": "multipart/mixed",
            "headers": [
                {"name": "From", "value": "Örnek Düzenleyen <organizer@example.com>"},
                {"name": "Subject", "value": subject},
                {"name": "Date", "value": received.strftime("%a, %d %b %Y %H:%M:%S %z")},
                {"name": "Message-ID", "value": f"<{message_id}@example.com>"},
            ],
            "parts": parts,
        },
    }


def _invite(uid, summary, start, end, *extra, method="REQUEST", sequence=0):
    return "\r\n".join((
        "BEGIN:VCALENDAR", "VERSION:2.0", f"METHOD:{method}", "BEGIN:VEVENT",
        f"UID:{uid}@example.com", f"SUMMARY:{summary}", f"SEQUENCE:{sequence}",
        f"DTSTART{start}", f"DTEND{end}", *extra, "END:VEVENT", "END:VCALENDAR", "",
    ))


LOCAL = ";TZID=Europe/Istanbul:"
MONDAY = datetime(2026, 8, 10, 9, 0)
TUESDAY = datetime(2026, 8, 11, 9, 0)

INBOX = (
    # 07:00 UTC is 10:00 in Istanbul.
    _message("butce", "Davet: Bütçe toplantısı", MONDAY, calendar=_invite(
        "butce", "Bütçe toplantısı", ":20260812T070000Z", ":20260812T080000Z",
        "LOCATION:Toplantı Odası 1", "URL:https://teams.microsoft.com/l/meetup-join/ornek")),
    # Overlaps the budget meeting by half an hour.
    _message("satis", "Davet: Satış görüşmesi", MONDAY, calendar=_invite(
        "satis", "Satış görüşmesi", f"{LOCAL}20260812T103000", f"{LOCAL}20260812T113000")),
    # Invited, then cancelled.
    _message("iptal-1", "Davet: Vazgeçilen sunum", MONDAY, calendar=_invite(
        "iptal", "Vazgeçilen sunum", f"{LOCAL}20260812T140000", f"{LOCAL}20260812T150000")),
    _message("iptal-2", "İptal: Vazgeçilen sunum", TUESDAY, calendar=_invite(
        "iptal", "Vazgeçilen sunum", f"{LOCAL}20260812T140000", f"{LOCAL}20260812T150000",
        "STATUS:CANCELLED", method="CANCEL", sequence=1)),
    # Moved from today 16:00 to tomorrow 09:00.
    _message("tasinan-1", "Davet: Tedarikçi görüşmesi", MONDAY, calendar=_invite(
        "tasinan", "Tedarikçi görüşmesi", f"{LOCAL}20260812T160000", f"{LOCAL}20260812T170000")),
    _message("tasinan-2", "Güncelleme: Tedarikçi görüşmesi", TUESDAY, calendar=_invite(
        "tasinan", "Tedarikçi görüşmesi", f"{LOCAL}20260813T090000", f"{LOCAL}20260813T100000",
        sequence=1)),
    # Every Thursday: 6, 13, 20, 27 August.
    _message("ekip", "Davet: Haftalık ekip toplantısı", MONDAY, calendar=_invite(
        "ekip", "Haftalık ekip toplantısı", f"{LOCAL}20260806T150000", f"{LOCAL}20260806T160000",
        "RRULE:FREQ=WEEKLY;COUNT=4")),
    _message("bayi", "Davet: Bayi toplantısı", MONDAY, calendar=_invite(
        "bayi", "Bayi toplantısı", f"{LOCAL}20260825T110000", f"{LOCAL}20260825T120000")),
    # Plain text; "tomorrow" counts from the day it was received.
    _message("proje", "Proje toplantısı", TUESDAY,
             body="Merhaba, toplantımız yarın saat 14:30'da yapılacaktır."),
    # Not meetings for this inbox: an advert and an archived invitation.
    _message("reklam", "Yaz kampanyası", TUESDAY,
             body="İndirim 12 Ağustos 2026 saat 23:59'a kadar geçerli."),
    _message("arsiv", "Davet: Arşivlenmiş görüşme", MONDAY, labels=(), calendar=_invite(
        "arsiv", "Arşivlenmiş görüşme", f"{LOCAL}20260812T170000", f"{LOCAL}20260812T180000")),
)
LATE_CANCELLATION = _message(
    "butce-iptal", "İptal: Bütçe toplantısı", MORNING, calendar=_invite(
        "butce", "Bütçe toplantısı", ":20260812T070000Z", ":20260812T080000Z",
        "STATUS:CANCELLED", method="CANCEL", sequence=1))


class SyntheticGmail:
    """Stands in for ``GmailApi``: same results, no Google client."""

    def __init__(self, messages, error=None):
        self.messages = {message["id"]: message for message in messages}
        self.arrived = []
        self.error = error

    def deliver(self, message):
        self.messages[message["id"]] = message
        self.arrived.append(message)

    def get_profile(self):
        if self.error is not None:
            raise self.error
        return {"emailAddress": ACCOUNT, "historyId": "1"}

    def iter_message_ids(self, _query):
        # The real query is limited to INBOX, but sync must not rely on that alone.
        return iter(self.messages)

    def get_messages_batch(self, ids, format="full"):
        return {message_id: self.messages[message_id] for message_id in ids}

    def get_message(self, message_id, format="full"):
        return self.messages[message_id]

    def get_attachment(self, _message_id, _attachment_id):
        raise AssertionError("synthetic messages carry their attachments inline")

    def iter_history(self, _start_history_id):
        added = [
            {"message": {"id": message["id"], "labelIds": message["labelIds"]}}
            for message in self.arrived
        ]
        yield {"historyId": "2", "history": [{"messagesAdded": added}]}


# ----------------------------------------------------------------------- world

class World:
    """One isolated runtime: clock, inbox, state files and recorded messages."""

    def __init__(self, home):
        import main
        import telegram_listener
        from mail_digest.delivery import telegram
        from mail_digest.sources import gmail
        from mail_digest.sources.gmail.sync import GmailSynchronizer

        self.home = home
        self.entry = main
        self.listener = telegram_listener
        self.now = MORNING
        self.gmail = SyntheticGmail(INBOX)
        self.sent = []
        self.log = ""
        self.update_id = 0

        for name, module in list(sys.modules.items()):
            if name.startswith("mail_digest") and hasattr(module, "local_now"):
                setattr(module, "local_now", lambda: self.now)
        setattr(gmail, "build_service", lambda: None)
        setattr(gmail, "GmailApi", lambda _service: self.gmail)
        setattr(gmail, "GmailSynchronizer", lambda api, store: GmailSynchronizer(
            api, store, now_ms=self._now_ms, batch_pause_seconds=0))
        setattr(telegram.requests, "post", self._record)

    def _now_ms(self):
        return int(self.now.replace(tzinfo=ZoneInfo("Europe/Istanbul")).timestamp() * 1000)

    def _record(self, _url, json, timeout):
        self.sent.append(json["text"])
        return SimpleNamespace(status_code=200, json=lambda: {"ok": True})

    def reset(self, messages=INBOX, error=None):
        state = self.home / ".hermes_local_automation"
        shutil.rmtree(state, ignore_errors=True)
        state.mkdir(mode=0o700)
        credentials = state / "telegram.env"
        credentials.write_text(f"TELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_CHAT_ID={CHAT_ID}\n")
        credentials.chmod(0o600)
        self.now = MORNING
        self.gmail = SyntheticGmail(messages, error)
        self.sent = []
        self.log = ""

    def _captured(self, action):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = action()
        self.log += output.getvalue()
        return result

    def run_cli(self, *arguments):
        previous, sys.argv = sys.argv, ["main.py", *arguments]
        try:
            return self._captured(self.entry.main)
        finally:
            sys.argv = previous

    def command(self, text):
        self.update_id += 1
        update = {
            "update_id": self.update_id,
            "message": {"text": text, "chat": {"id": CHAT_ID, "type": "private"}},
        }
        return self._captured(lambda: self.listener.process_update(update, TOKEN, CHAT_ID))


# ---------------------------------------------------------------------- checks

BUDGET = (
    "• 10:00–11:00 — Bütçe toplantısı",
    "  Yer: Toplantı Odası 1",
    "  Katılım: https://teams.microsoft.com/l/meetup-join/ornek",
)
PROJECT = ("• 14:30 — Proje toplantısı", "  Dikkat: düşük güvenli ayrıştırma")
TODAY = (
    "📅 Bugünkü toplantılar — 12 Ağustos 2026",
    *BUDGET,
    "• 10:30–11:30 — Satış görüşmesi",
    "⚠️ Dikkat gerektirenler",
    *PROJECT,
)


def digest_problems(world, meetings, lines):
    """Compare the single message sent with hand-written lines, in order."""

    if len(world.sent) != 1:
        return [f"1 mesaj bekleniyordu, {len(world.sent)} gönderildi"]
    message = world.sent[0]
    problems = []
    remaining = message.splitlines()
    for line in lines:
        if line in remaining:
            remaining = remaining[remaining.index(line) + 1:]
        else:
            problems.append(f"satır yok veya sırası yanlış: {line!r}")
    count = sum(line.startswith("• ") for line in message.splitlines())
    if count != meetings:
        problems.append(f"{meetings} toplantı bekleniyordu, {count} yazıldı")
    return problems


def check_morning(world):
    code = world.run_cli("--scheduled")
    problems = [] if code == 0 else [f"çıkış kodu {code}"]
    return problems + digest_problems(world, 3, TODAY)


def check_today(world):
    world.command("/bugün")
    return digest_problems(world, 3, TODAY)


def check_week(world):
    world.command("/hafta")
    return digest_problems(world, 5, (
        "🗓️ Haftalık toplantılar — 12 Ağustos 2026 / 18 Ağustos 2026",
        "Çarşamba — 12 Ağustos 2026",
        "• 10:00–11:00 — Bütçe toplantısı ⚠️ Çakışma",
        "• 10:30–11:30 — Satış görüşmesi ⚠️ Çakışma",
        "Perşembe — 13 Ağustos 2026",
        "• 09:00–10:00 — Tedarikçi görüşmesi",
        "• 15:00–16:00 — Haftalık ekip toplantısı",
        "⚠️ Dikkat gerektirenler",
        *PROJECT,
    ))


def check_upcoming(world):
    world.command("/gelecek_toplantılar")
    return digest_problems(world, 6, (
        "📅 Bugün ve sonraki toplantılar",
        "12 Ağustos 2026",
        *BUDGET,
        "• 10:30–11:30 — Satış görüşmesi",
        "13 Ağustos 2026",
        "• 09:00–10:00 — Tedarikçi görüşmesi",
        "• 15:00–16:00 — Haftalık ekip toplantısı 🔁 Tekrarlayan",
        "25 Ağustos 2026",
        "• 11:00–12:00 — Bayi toplantısı",
        "⚠️ Dikkat gerektirenler",
        *PROJECT,
    ))


def check_attention(world):
    world.command("/dikkat")
    return digest_problems(world, 1, ("⚠️ Dikkat gerektirenler", "12 Ağustos 2026", *PROJECT))


def check_reminder(world):
    """Ten minutes before the 10:00 meeting: one reminder, never repeated."""

    world.now = datetime(2026, 8, 12, 9, 50)
    world.run_cli("--reminder")
    problems = digest_problems(world, 1, (
        "⏰ Toplantı hatırlatması",
        "• 10:00–11:00 — Bütçe toplantısı (10 dk kaldı)",
        *BUDGET[1:],
    ))
    world.now += timedelta(minutes=5)
    world.run_cli("--reminder")
    if len(world.sent) > 1:
        problems.append("aynı toplantı ikinci kez hatırlatıldı")
    return problems


def check_late_cancellation(world):
    """A cancellation that arrives after the first sync removes the meeting."""

    world.command("/bugün")
    world.sent.clear()
    world.gmail.deliver(LATE_CANCELLATION)
    world.command("/bugün")
    return digest_problems(world, 2, ("• 10:30–11:30 — Satış görüşmesi", *PROJECT))


def check_empty_day(world):
    world.reset(messages=())
    world.command("/bugün")
    return digest_problems(world, 0, ("📅 12 Ağustos 2026", "Bugün toplantı yok."))


def check_gmail_failure(world):
    """A Gmail error must never look like a day without meetings."""

    from mail_digest.sources.gmail.api import GmailApiError

    world.reset(error=GmailApiError("synthetic failure", http_status=503))
    code = world.run_cli("--scheduled")
    problems = [] if code == 1 else [f"08:00 çalışması 1 yerine {code} koduyla bitti"]
    if world.sent:
        problems.append("Gmail hatasında 08:00 özeti gönderildi")
        world.sent.clear()
    world.command("/bugün")
    return problems + digest_problems(world, 0, (
        "Özet tamamlanamadı; yinelenmemesi için bu komut tekrar çalıştırılmayacak.",
    ))


CHECKS = {
    "sabah-0800": check_morning,
    "bugun": check_today,
    "hafta": check_week,
    "gelecek": check_upcoming,
    "dikkat": check_attention,
    "hatirlatma": check_reminder,
    "sonradan-iptal": check_late_cancellation,
    "bos-gun": check_empty_day,
    "gmail-hatasi": check_gmail_failure,
}


@dataclass(frozen=True)
class Leak:
    marker: str
    label: str


LEAKS = (Leak(PRIVATE_BODY, "mail gövdesi"), Leak(TOKEN, "bot token'ı"), Leak(ACCOUNT, "hesap adresi"))


def leak_problems(messages, log):
    problems = []
    for leak in LEAKS:
        if any(leak.marker in message for message in messages):
            problems.append(f"{leak.label} mesaja sızdı")
        if leak.marker in log:
            problems.append(f"{leak.label} loga sızdı")
    return problems


def _block_network():
    def refuse(_self, _address):
        raise RuntimeError("verify_digest: network access is disabled")

    setattr(socket.socket, "connect", refuse)
    setattr(socket.socket, "connect_ex", refuse)


def _run_checks(root, selected):
    _block_network()
    sys.path.insert(0, str(root))
    world = World(Path.home())
    if Path(world.entry.__file__).resolve().parent != root:
        print("HATA: kod geçici kopyadan yüklenmedi")
        return 1
    failed = []
    for name in selected:
        print(f"\n===== {name} =====")
        world.reset()
        try:
            problems = CHECKS[name](world)
        except Exception as exc:
            problems = [f"kontrol çalışmadı: {type(exc).__name__}: {exc}"]
        print("\n---\n".join(world.sent) or "(mesaj gönderilmedi)")
        problems += leak_problems(world.sent, world.log)
        for problem in problems:
            print(f"HATA: {problem}")
        if problems:
            failed.append(name)
            print(f"Çalışma kaydı:\n{world.log}")
        print(f"--> {'BAŞARISIZ' if problems else 'TAMAM'}")
    print(f"\nSonuç: {len(selected) - len(failed)}/{len(selected)} kontrol geçti.")
    if failed:
        print("Başarısız: " + ", ".join(failed))
    return 1 if failed else 0


def child_environment(root, environ):
    """Allow-list environment: nothing may point at real credentials or state."""

    env = {name: environ[name] for name in PASSED_ENV if name in environ}
    return {
        **env,
        "HOME": str(root / "home"),
        "MAIL_SOURCE": "gmail",
        "MAIL_DIGEST_TARGET_EMAIL": ACCOUNT,
        "MAIL_DIGEST_LOCK_FILE": str(root / "digest.lock"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONWARNINGS": "ignore::FutureWarning",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Verify the digest messages on a synthetic inbox (never sends)"
    )
    parser.add_argument(
        "--check", action="append", choices=tuple(CHECKS), help="run only this check; repeatable"
    )
    parser.add_argument("--run-in-copy", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    selected = list(dict.fromkeys(args.check or CHECKS))
    if args.run_in_copy:
        return _run_checks(PROJECT_ROOT, selected)

    root = Path(tempfile.mkdtemp(prefix="inbox-verify-")).resolve()
    try:
        for name in COPIED:
            source = PROJECT_ROOT / name
            if source.is_dir():
                shutil.copytree(source, root / name, ignore=shutil.ignore_patterns("__pycache__"))
            else:
                shutil.copy2(source, root / name)
        (root / "home").mkdir(mode=0o700)
        command = [sys.executable, str(root / "scripts" / Path(__file__).name), "--run-in-copy"]
        for name in selected:
            command += ["--check", name]
        return subprocess.run(
            command, cwd=root, env=child_environment(root, os.environ), check=False
        ).returncode
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())

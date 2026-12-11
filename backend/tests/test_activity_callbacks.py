import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.bot import runner
from app.db.models import AppUser, AuditLog, PprEvent, PprNotification
from app.db.session import Base
from app.services.ppr_service import get_notification, take_notification
from app.services.statuses import PPR_STATUS_IN_PROGRESS, PPR_STATUS_VERIFIED


EXPIRED_QUERY = "Bad Request: query is too old and response timeout expired or query ID is invalid"


class ActivityCallbackTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:", future=True)
        self.SessionLocal = sessionmaker(bind=self.engine, future=True)
        Base.metadata.create_all(self.engine)
        self.session_patch = patch.object(runner, "SessionLocal", self.SessionLocal)
        self.session_patch.start()
        self.addCleanup(self.session_patch.stop)
        self.addCleanup(self.engine.dispose)
        with self.SessionLocal() as db:
            db.add(AppUser(telegram_id="1001", username="checker", full_name="Checker", role="checker"))
            db.commit()

    def make_callback(self, action, user_id=1001):
        with self.SessionLocal() as db:
            event = PprEvent(external_id=f"CALLBACK-{action}", title="Test activity")
            db.add(event)
            db.flush()
            notif = PprNotification(ppr_event_id=event.id, type="start", scheduled_at=datetime(2026, 12, 11, 8))
            db.add(notif)
            db.commit()
            notification_id = notif.id
            if action == "check":
                take_notification(db, notification_id, "1001", "@checker")
        return SimpleNamespace(
            id="test-query",
            data=f"{action}:{notification_id}",
            from_user=SimpleNamespace(id=user_id, username="checker", first_name="Checker", last_name=None),
            message=SimpleNamespace(chat=SimpleNamespace(id=-100123), message_id=42),
            answer=AsyncMock(),
        )

    def assert_saved(self, callback, action):
        with self.SessionLocal() as db:
            notif = get_notification(db, int(callback.data.split(":")[1]))
            self.assertEqual(notif.event.ppr_status, PPR_STATUS_IN_PROGRESS if action == "take" else PPR_STATUS_VERIFIED)
            self.assertEqual(notif.telegram_message_id, "42")
            audit_action = "take" if action == "take" else "verify"
            self.assertEqual(db.query(AuditLog).filter_by(notification_id=notif.id, action=audit_action).count(), 1)

    async def test_slow_message_edit_does_not_expire_callback_answer(self):
        for action in ("take", "check"):
            with self.subTest(action=action):
                callback = self.make_callback(action)
                edited = False

                async def answer(*args, **kwargs):
                    if edited:
                        raise TelegramBadRequest(method=AnswerCallbackQuery(callback_query_id=callback.id), message=EXPIRED_QUERY)

                async def edit(**kwargs):
                    nonlocal edited
                    edited = True  # Advance past the query lifetime without sleeping.

                callback.answer.side_effect = answer
                bot = SimpleNamespace(edit_message_text=AsyncMock(side_effect=edit))
                await getattr(runner, f"on_{action}")(callback, bot)
                callback.answer.assert_awaited_once()
                bot.edit_message_text.assert_awaited_once()
                self.assert_saved(callback, action)

    async def test_already_expired_answer_still_updates_message(self):
        for action in ("take", "check"):
            with self.subTest(action=action):
                callback = self.make_callback(action)
                callback.answer.side_effect = TelegramBadRequest(
                    method=AnswerCallbackQuery(callback_query_id=callback.id), message=EXPIRED_QUERY
                )
                bot = SimpleNamespace(edit_message_text=AsyncMock())
                await getattr(runner, f"on_{action}")(callback, bot)
                callback.answer.assert_awaited_once()
                bot.edit_message_text.assert_awaited_once()
                self.assert_saved(callback, action)

    async def test_unauthorized_user_cannot_change_status(self):
        for action in ("take", "check"):
            with self.subTest(action=action):
                callback = self.make_callback(action, user_id=999)
                bot = SimpleNamespace(edit_message_text=AsyncMock())
                await getattr(runner, f"on_{action}")(callback, bot)
                callback.answer.assert_awaited_once_with("Нет доступа", show_alert=True)
                bot.edit_message_text.assert_not_awaited()
                with self.SessionLocal() as db:
                    self.assertEqual(db.query(AuditLog).filter_by(user_id="999").count(), 0)

    async def test_check_without_take_keeps_conflict_alert(self):
        callback = self.make_callback("take")
        callback.data = callback.data.replace("take:", "check:")
        bot = SimpleNamespace(edit_message_text=AsyncMock())
        await runner.on_check(callback, bot)
        callback.answer.assert_awaited_once_with("Сначала возьмите ППР в работу", show_alert=True)
        bot.edit_message_text.assert_not_awaited()

    async def test_unrelated_bad_request_is_not_suppressed(self):
        callback = self.make_callback("take")
        callback.answer.side_effect = TelegramBadRequest(
            method=AnswerCallbackQuery(callback_query_id=callback.id), message="Bad Request: QUERY_ID_EMPTY"
        )
        with self.assertRaisesRegex(TelegramBadRequest, "QUERY_ID_EMPTY"):
            await runner.on_take(callback, SimpleNamespace(edit_message_text=AsyncMock()))


if __name__ == "__main__":
    unittest.main()

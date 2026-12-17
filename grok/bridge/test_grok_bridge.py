#!/usr/bin/env python3
"""Tests for grok_bridge: splitting, result parsing, allowlist, /new, queue, resume flag."""
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import grok_bridge as gb  # noqa: E402


class Fake(gb.Bridge):
    def __init__(self, tmp):
        super().__init__({"TELEGRAM_BOT_TOKEN": "x", "ALLOWED_CHAT": "42", "AGENT_DIR": tmp,
                          "STATE_DIR": os.path.join(tmp, "state")})
        self.sent = []

    def send(self, text, chat=None, reply_to=None):
        self.sent.append(text)
        self.sent_to = getattr(self, "sent_to", []) + [(chat, reply_to)]


class FakeGroup(Fake):
    """Curator mode (lesson «ИИ-куратор» on Grok, 26.11): the bot also answers in the course group."""
    def __init__(self, tmp):
        gb.Bridge.__init__(self, {"TELEGRAM_BOT_TOKEN": "x", "ALLOWED_CHAT": "42", "AGENT_DIR": tmp,
                                  "STATE_DIR": os.path.join(tmp, "state"), "GROUP_CHATS": "-100500",
                                  "BOT_USERNAME": "kurator_bot"})
        self.sent = []


class T(unittest.TestCase):
    def test_chunks_respect_limit_and_lines(self):
        text = ("строка " * 50 + "\n") * 40
        parts = gb.chunks(text, 1000)
        self.assertTrue(all(len(p) <= 1000 for p in parts))
        self.assertEqual("".join(parts).replace("\n", "").replace(" ", ""),
                         text.replace("\n", "").replace(" ", ""))

    def test_chunks_empty(self):
        self.assertEqual(gb.chunks("  "), ["(пустой ответ)"])

    def test_parse_result_ok(self):
        out = 'noise\n{"type":"result","is_error":false,"result":"ответ","session_id":"s1"}\n'
        self.assertEqual(gb.parse_result(out), ("ответ", "s1", False))

    def test_parse_result_garbage_is_error(self):
        ans, sid, err = gb.parse_result("Error: not logged in")
        self.assertTrue(err)
        self.assertIsNone(sid)
        self.assertIn("not logged in", ans)

    def test_allowlist_ignores_strangers(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = Fake(tmp)
            b.handle({"chat": {"id": 7}, "text": "привет"})
            self.assertEqual(b.queue, [])
            self.assertEqual(b.sent, [])

    def test_group_student_message_becomes_tagged_task(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = FakeGroup(tmp)
            b.handle({"chat": {"id": -100500, "type": "supergroup"}, "message_id": 77,
                      "from": {"id": 9, "first_name": "Анна", "username": "anna_k"}, "text": "агент молчит, что делать?"})
            self.assertEqual(len(b.queue), 1)
            item = b.queue[0]
            self.assertEqual((item["kind"], item["chat"], item["reply_to"]), ("group", "-100500", 77))
            self.assertIn("[ник автора для отметки: @anna_k]", item["text"])
            self.assertIn("агент молчит", item["text"])
            self.assertEqual(b.sent, [])  # no «отвечу после» noise in the group

    def test_group_owner_only_on_mention(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = FakeGroup(tmp)
            b.handle({"chat": {"id": -100500}, "message_id": 1, "from": {"id": 42, "first_name": "Вика"}, "text": "всем привет"})
            self.assertEqual(b.queue, [])
            b.handle({"chat": {"id": -100500}, "message_id": 2, "from": {"id": 42, "first_name": "Вика"},
                      "text": "@kurator_bot ответь Анне"})
            self.assertEqual(len(b.queue), 1)

    def test_group_without_nick_and_foreign_group_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = FakeGroup(tmp)
            b.handle({"chat": {"id": -100999}, "message_id": 3, "from": {"id": 5}, "text": "чужая группа"})
            self.assertEqual(b.queue, [])
            b.handle({"chat": {"id": -100500}, "message_id": 4, "from": {"id": 5, "first_name": "Олег"}, "text": "вопрос"})
            self.assertIn("у автора нет ника", b.queue[0]["text"])

    def test_group_silence_is_not_delivered(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = FakeGroup(tmp)
            self.assertTrue(gb.is_silence("МОЛЧУ"))
            self.assertTrue(gb.is_silence("  NO_REPLY "))
            self.assertFalse(gb.is_silence("@anna_k Анна, откройте окно агента"))
            self.assertIn("МОЛЧУ", b.render({"kind": "group", "text": "x", "chat": "-100500", "reply_to": 1}))

    def test_new_clears_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = Fake(tmp)
            b._write(b.session_file, "abc")
            b.handle({"chat": {"id": 42}, "text": "/new"})
            self.assertEqual(b._read(b.session_file), "")
            self.assertEqual(len(b.sent), 1)

    def test_queue_and_busy_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = Fake(tmp)
            b.handle({"chat": {"id": 42}, "text": "раз"})
            b.handle({"chat": {"id": 42}, "text": "два"})
            self.assertEqual(b.queue, ["раз", "два"])
            self.assertEqual(len(b.sent), 1)  # only the second gets «отвечу после»

    def test_ask_resumes_and_saves_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = os.path.join(tmp, "agent")
            with open(fake, "w") as f:
                f.write('#!/bin/sh\necho "$@" > "$(dirname "$0")/args.txt"\n'
                        'echo \'{"type":"result","is_error":false,"result":"ok","session_id":"s2"}\'\n')
            os.chmod(fake, os.stat(fake).st_mode | stat.S_IEXEC)
            old = gb.AGENT_BIN
            gb.AGENT_BIN = fake
            try:
                b = Fake(tmp)
                b._write(b.session_file, "s1")
                self.assertEqual(b.ask_oneshot("вопрос"), ("ok", False))
                self.assertIn("--resume s1", open(os.path.join(tmp, "args.txt")).read())
                self.assertEqual(b._read(b.session_file), "s2")
            finally:
                gb.AGENT_BIN = old


    def test_reminder_add_due_done(self):
        import remind, datetime as dt
        with tempfile.TemporaryDirectory() as tmp:
            remind.BASE = tmp
            remind.main(["add", "--agent", "x", "--at", (dt.datetime.now()+dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M"), "--tz", "Asia/Bangkok", "--text", "сервер"])
            self.assertEqual(remind.due("x"), [])
            later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)
            items = remind.due("x", later)
            self.assertEqual(len(items), 1)
            remind.mark_done("x", items[0]["id"])
            self.assertEqual(remind.due("x", later), [])



    def test_same_time_reminder_is_not_doubled(self):
        """Vika 25.11: «оплатить сервер» came twice — the agent added it two times."""
        import remind, datetime as dt
        with tempfile.TemporaryDirectory() as tmp:
            remind.BASE = tmp
            at = (dt.datetime.now() + dt.timedelta(days=1)).strftime("%Y-%m-%d %H:%M")
            remind.main(["add", "--agent", "x", "--at", at, "--text", "оплатить сервер"])
            remind.main(["add", "--agent", "x", "--at", at, "--text", "Оплатить сервер VDSINA"])
            live = [it for it in remind.load("x") if not it["done"]]
            self.assertEqual(len(live), 1)
            self.assertEqual(live[0]["text"], "Оплатить сервер VDSINA")

    def test_different_reminders_same_time_both_kept(self):
        """25.11 student test: techspec's «оплатить сервер» replaced «позвонить в школу» set for the same 10:00."""
        import remind, datetime as dt
        with tempfile.TemporaryDirectory() as tmp:
            remind.BASE = tmp
            at = (dt.datetime.now() + dt.timedelta(days=2)).strftime("%Y-%m-%d") + " 10:00"
            remind.main(["add", "--agent", "x", "--at", at, "--text", "позвонить в школу Маши"])
            remind.main(["add", "--agent", "x", "--at", at, "--text", "оплатить сервер"])
            self.assertEqual(len([it for it in remind.load("x") if not it["done"]]), 2)

    def test_voice_key_added_later_is_picked_up(self):
        """25.11 lesson «навыки и голосовые» on Grok: key written into the bridge env after start works at once."""
        with tempfile.TemporaryDirectory() as tmp:
            st = os.path.join(tmp, "state-x"); os.makedirs(st)
            b = gb.Bridge({"TELEGRAM_BOT_TOKEN": "t", "ALLOWED_CHAT": "1", "AGENT_DIR": tmp, "STATE_DIR": st})
            self.assertEqual(b.groq_key(), "")
            open(os.path.join(tmp, "x.env"), "w").write("TELEGRAM_BOT_TOKEN=t\nGROQ_API_KEY=gsk_test\n")
            self.assertEqual(b.groq_key(), "gsk_test")

    def test_env_file_quotes_are_stripped(self):
        """26.11: OWNER_FORMS is written quoted so `set -a; . file` works in bash; the bridge must not keep the quotes."""
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as f:
            f.write('OWNER_FORMS="владелец|владельца|владельцу"\nMODEL=grok-4.7-high\nX=\'a\'\n')
        env = gb.load_env(f.name)
        os.unlink(f.name)
        self.assertEqual(env["OWNER_FORMS"], "владелец|владельца|владельцу")
        self.assertEqual(env["MODEL"], "grok-4.7-high")
        self.assertEqual(env["X"], "a")

    def test_room_forwarder_turns_typed_line_into_task(self):
        """25.11: cron scripts type tasks into the old Claude room — after the move they must reach the Grok agent."""
        import room_forwarder, json
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(room_forwarder.forward("x", "ЗАДАЧА ОТ ПЛАНИРОВЩИКА: диск\n", root=tmp))
            self.assertFalse(room_forwarder.forward("x", "   \n", root=tmp))
            items = [json.loads(l) for l in open(os.path.join(tmp, "state-x", "inbox.jsonl"))]
            self.assertEqual(items, [{"kind": "schedule", "id": "комната", "text": "ЗАДАЧА ОТ ПЛАНИРОВЩИКА: диск"}])

    def test_reminder_list_in_owner_zone(self):
        """25.11 student test: a Moscow student's reminders were listed «(Таиланд)»."""
        import remind, datetime as dt, io, contextlib
        with tempfile.TemporaryDirectory() as tmp:
            remind.BASE = tmp
            at = (dt.datetime.now() + dt.timedelta(days=2)).strftime("%Y-%m-%d") + " 10:00"
            remind.main(["add", "--agent", "x", "--at", at, "--tz", "Europe/Moscow", "--text", "школа"])
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                remind.main(["list", "--agent", "x"])
            self.assertIn("10:00 (МСК) — школа", buf.getvalue())

    def test_due_reminders_go_to_agent_as_one_warm_turn(self):
        """Vika 25.11: reminders must sound like the live Anya, not a dry «Напоминание: x»."""
        import grok_bridge as gb, remind, datetime as dt
        with tempfile.TemporaryDirectory() as tmp:
            remind.BASE = tmp
            past = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
            remind.save("x", [{"id": 1, "due_utc": past.isoformat(), "text": "оплатить сервер", "done": False},
                              {"id": 2, "due_utc": past.isoformat(), "text": "позвонить маме", "done": False}])
            b = gb.Bridge.__new__(gb.Bridge)
            b.agent = "x"
            got = []
            b.enqueue = got.append
            b.fire_reminders()
            self.assertEqual(len(got), 1)
            self.assertEqual(got[0]["kind"], "remind")
            self.assertEqual(remind.due("x"), [])
            prompt = b.render(got[0])
            self.assertIn("оплатить сервер", prompt)
            self.assertIn("позвонить маме", prompt)
            self.assertIn("живо", prompt)
            self.assertIn("Напоминание: оплатить сервер", b.plain_reminder(got[0]))



class RoomTest(unittest.TestCase):
    """Vika 30.11: `grok <имя>` must work like the Claude tmux room — see what the agent does, talk to it."""
    def test_live_log_shows_turn_steps_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = Fake(tmp)
            b.live("📩 Сообщение из Telegram: привет")
            b.on_event("tool", "Read file")
            b.on_event("text", "Смотрю")
            b.on_event("text", " дальше")  # one «пишет ответ» per stretch of text
            b.on_event("tool", "Run command")
            b.live("✅ Ответил за 0 мин 5 с:\nстрока 1\nстрока 2")
            lines = open(os.path.join(b.state_dir, "live.log"), encoding="utf-8").read().splitlines()
            bodies = [l[9:] for l in lines]
            self.assertEqual(bodies, ["📩 Сообщение из Telegram: привет", "🔧 Read file", "✍️ пишет ответ…",
                                      "🔧 Run command", "✅ Ответил за 0 мин 5 с:", "строка 1", "строка 2"])
            self.assertRegex(lines[0], r"^\d\d:\d\d:\d\d ")

    def test_room_message_is_rendered_for_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = Fake(tmp)
            text = b.render({"kind": "room", "text": "почему ты молчишь?"})
            self.assertIn("КОМНАТЫ НА СЕРВЕРЕ", text)
            self.assertIn("почему ты молчишь?", text)
            self.assertIn("journalctl -u grok-bridge@state", text)

    def test_room_command_forward_busy_and_agents(self):
        import grok_room, json
        with tempfile.TemporaryDirectory() as tmp:
            open(os.path.join(tmp, "techspec.env"), "w").close()
            open(os.path.join(tmp, "marketer.env"), "w").close()
            self.assertEqual(grok_room.agents(tmp), ["marketer", "techspec"])
            self.assertTrue(grok_room.forward("techspec", "проверка\n", base=tmp))
            self.assertFalse(grok_room.forward("techspec", "  \n", base=tmp))
            items = [json.loads(l) for l in open(os.path.join(tmp, "state-techspec", "inbox.jsonl"))]
            self.assertEqual(items, [{"kind": "room", "text": "проверка"}])
            self.assertEqual(grok_room.busy_since(["10:00:00 ▶️ Агент запущен", "10:01:00 📩 Сообщение: x",
                                                   "10:01:05 🔧 Read file"]), "10:01:00")
            self.assertIsNone(grok_room.busy_since(["10:01:00 📩 Сообщение: x", "10:02:00 ✅ Ответил за 1 мин 0 с:",
                                                    "         текст ответа"]))
            self.assertIsNone(grok_room.busy_since([]))


class TwoOwnersTest(unittest.TestCase):
    """30.11: a student shares her team with a partner — ALLOWED_CHAT «id1,id2», each answered in own chat."""
    def test_second_owner_is_heard_and_answered_in_own_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = gb.Bridge({"TELEGRAM_BOT_TOKEN": "x", "ALLOWED_CHAT": "42, 77", "AGENT_DIR": tmp,
                           "STATE_DIR": os.path.join(tmp, "state")})
            b.sent = []
            b.send = lambda text, chat=None, reply_to=None: b.sent.append((text, chat))
            self.assertEqual(b.chat, "42")
            b.handle({"chat": {"id": 42}, "text": "от владельца"})
            b.handle({"chat": {"id": 77}, "text": "от партнёра"})
            b.handle({"chat": {"id": 99}, "text": "чужой"})
            self.assertEqual(b.queue[0], "от владельца")
            self.assertEqual(b.queue[1], {"kind": "vika", "text": "от партнёра", "chat": "77"})
            self.assertEqual(len(b.queue), 2)
            self.assertEqual(b.sent, [("Принял, отвечу после текущего ответа.", "77")])
            self.assertIn("второй человек", b.render(b.queue[1]))
            b.handle({"chat": {"id": 77}, "text": "/new"})
            self.assertEqual(b.sent[-1][1], "77")


class VideoAlbumTest(unittest.TestCase):
    def test_video_and_album_become_one_prompt(self):
        import grok_bridge as gb
        b = gb.Bridge.__new__(gb.Bridge)
        b.chat, b.queue, b.lock, b.wake = "1", [], threading.Lock(), threading.Event()
        b.albums, b.album_timers = {}, {}
        b.state_dir = tempfile.mkdtemp(); b.session_file = os.path.join(b.state_dir, "s")
        b.download = lambda fid, suf: f"/in/{fid}{suf}"
        b.send = lambda *a, **k: None
        b._save_pending = lambda: None
        gb.ALBUM_WAIT = 0.2
        for i, cap in enumerate(["Смонтируй", None, None]):
            m = {"chat": {"id": 1}, "media_group_id": "g", "video": {"file_id": f"v{i}", "file_size": 1000}}
            if cap: m["caption"] = cap
            b.handle(m)
        time.sleep(0.5)
        self.assertEqual(len(b.queue), 1)
        p = b.queue[0]
        self.assertIn("альбом: 3", p); self.assertIn("/in/v0.mp4", p); self.assertIn("/in/v2.mp4", p); self.assertIn("Смонтируй", p)

    def test_big_video_is_reported_not_dropped(self):
        import grok_bridge as gb
        b = gb.Bridge.__new__(gb.Bridge)
        b.download = lambda *a: self.fail("must not download >20MB")
        p = b.to_prompt({"video": {"file_id": "x", "file_size": 30 * 1024 * 1024}})
        self.assertIn("НЕ СКАЧАН", p); self.assertIn("20 МБ", p)


class TasksTest(unittest.TestCase):
    def setUp(self):
        import tasks
        self.t = tasks
        self.home = tempfile.mkdtemp()
        tasks.BASE = self.home
        for a in ("marketer", "montazher"):
            os.makedirs(os.path.join(self.home, f"state-{a}"))

    def test_handoff_goes_to_inbox_and_pingpong_blocked(self):
        t = self.t
        self.assertIn("передал", t.handoff("marketer", "montazher", "смонтируй"))
        items = t.take_inbox("montazher")
        self.assertEqual(items, [{"kind": "handoff", "from": "marketer", "text": "смонтируй"}])
        self.assertEqual(t.take_inbox("montazher"), [])
        open(os.path.join(self.home, "state-montazher", "origin.txt"), "w").write("handoff")
        self.assertIn("ОТКАЗ", t.handoff("montazher", "marketer", "назад"))
        self.assertIn("нет такого", t.handoff("marketer", "nobody", "x"))

    def test_cron(self):
        import datetime as dt
        m = self.t.cron_match
        mon10 = dt.datetime(2026, 11, 23, 10, 0)  # Monday
        self.assertTrue(m("0 10 * * 1", mon10))
        self.assertFalse(m("0 10 * * 2", mon10))
        self.assertTrue(m("*/15 9-11 * * 1-5", mon10))
        self.assertTrue(m("0 10 * * 0", dt.datetime(2026, 11, 29, 10, 0)))  # Sunday as 0
        self.assertTrue(m("0 10 * * 7", dt.datetime(2026, 11, 29, 10, 0)))  # Sunday as 7

    def test_due_schedule_in_tz(self):
        import datetime as dt
        t = self.t
        t.save_schedules("marketer", [{"id": 1, "cron": "0 10 * * 1", "tz": "Asia/Bangkok", "text": "план"}])
        utc = dt.datetime(2026, 11, 23, 3, 0, tzinfo=dt.timezone.utc)  # 10:00 Bangkok, Monday
        self.assertEqual([i["id"] for i in t.due_schedules("marketer", utc)], [1])
        self.assertEqual(t.due_schedules("marketer", utc + dt.timedelta(minutes=1)), [])

    def test_bridge_render_and_report_flow(self):
        import grok_bridge as gb
        b = gb.Bridge.__new__(gb.Bridge)
        self.assertIn("ЗАДАЧА ОТ АГЕНТА «маркетолог»", b.render({"kind": "handoff", "from": "marketer", "text": "x"}))
        self.assertIn("принято", b.render({"kind": "report", "from": "montazher", "text": "готово"}))
        self.assertEqual(b.render({"kind": "vika", "text": "привет"}), "привет")



class ReviewFixesTest(unittest.TestCase):
    """Grok techspec code review 24.11: hang, lost answer, lost voice/photo."""

    def test_silent_hang_is_killed(self):
        import subprocess as sp
        a = gb.Acp.__new__(gb.Acp)
        a.p = sp.Popen(["sleep", "30"], stdin=sp.PIPE, stdout=sp.PIPE, text=True)
        a.n, a.session = 0, "s"
        a._send = lambda o: None
        gb.KILL_GRACE = 0
        t0 = time.time()
        with self.assertRaises(sp.TimeoutExpired):
            a.call("session/prompt", {}, 1)
        self.assertLess(time.time() - t0, 10)

    def test_deliver_retries_then_succeeds(self):
        b = gb.Bridge.__new__(gb.Bridge)
        b.state_dir = tempfile.mkdtemp()
        calls = []
        def send(text):
            calls.append(text)
            if len(calls) < 3:
                raise OSError("telegram down")
        b.send = send
        real_sleep, gb.time.sleep = gb.time.sleep, lambda s: None
        try:
            self.assertTrue(b.deliver("ответ"))
        finally:
            gb.time.sleep = real_sleep
        self.assertEqual(len(calls), 3)

    def test_photo_download_failure_is_text(self):
        b = gb.Bridge.__new__(gb.Bridge)
        def boom(*a):
            raise OSError("network")
        b.download = boom
        p = b.to_prompt({"photo": [{"file_id": "x", "file_size": 100}]})
        self.assertIn("НЕ СКАЧАН", p)



class RulesRefreshTest(unittest.TestCase):
    def test_new_session_only_after_rules_change_and_quiet(self):
        b = gb.Bridge.__new__(gb.Bridge)
        b.dir = tempfile.mkdtemp(); b.session_file = os.path.join(b.dir, "s.txt")
        open(b.session_file, "w").write("sid1")
        rules = os.path.join(b.dir, "CLAUDE.md"); open(rules, "w").write("v1")
        os.utime(rules, (1000, 1000))
        self.assertFalse(b.refresh_if_rules_changed(now=2000))          # first look: remember
        os.utime(rules, (3000, 3000))
        self.assertFalse(b.refresh_if_rules_changed(now=2100))          # changed, but mid-conversation
        self.assertTrue(b.refresh_if_rules_changed(now=2100 + gb.RULES_IDLE))  # quiet 30 min → fresh session
        self.assertEqual(open(b.session_file).read().strip(), "")



class FriendlyErrorTest(unittest.TestCase):
    def test_limit_is_said_plainly(self):
        self.assertIn("Лимит подписки Grok", gb.friendly_error("Error: You have hit your usage limit. Upgrade your plan"))
        self.assertTrue(gb.friendly_error("boom").startswith("Ошибка агента: boom"))

    def test_cursor_payment_line_as_answer_is_said_plainly(self):
        # 03-04.12 Анастасия и Анна: Cursor returned this as a normal answer, the bridge forwarded it raw
        self.assertIn("недельный лимит подписки Grok", gb.limit_answer("Add a payment method to continue"))
        self.assertIn("через 5 дн.", gb.limit_answer("ActionRequiredError: Weekly usage limit reached. It resets in 5 days."))
        self.assertIsNone(gb.limit_answer("Готово, ролик собрал. Лимит kie.ai: 120 кредитов."))
        self.assertIsNone(gb.limit_answer("Add a payment method to continue. " + "x" * 400))



class TablesTest(unittest.TestCase):
    def test_table_becomes_lines(self):
        t = "Итог:\n\n| | Vietjet | Scoot |\n| --- | --- | --- |\n| Вылет | 18:00 | 18:55 |\n| Цена | 25 090 ₽ | 35 820 ₽ |\n\nКонец"
        out = gb.tables_to_text(t)
        self.assertNotIn("| ---", out)
        self.assertIn("Вылет: Vietjet — 18:00 · Scoot — 18:55", out)
        self.assertIn("Конец", out)


class NoteGroupTest(unittest.TestCase):
    def test_unknown_group_is_remembered_not_answered(self):
        """26.11 урок «ИИ-куратор»: группа, куда добавили бота, запоминается для `grok.py group <агент>`."""
        import tempfile, json as _j
        with tempfile.TemporaryDirectory() as d:
            b = gb.Bridge.__new__(gb.Bridge)
            b.state_dir, b.chat, b.groups = d, "42", set()
            b._write = lambda path, value: open(path, "w").write(value)
            b.enqueue = lambda *a, **k: self.fail("must not answer in an unknown group")
            b.handle({"chat": {"id": -100777, "type": "supergroup", "title": "Курс"}, "from": {"id": 5}, "text": "Проверка куратора"})
            seen = _j.load(open(os.path.join(d, "seen-groups.json")))
            self.assertEqual(seen["-100777"]["title"], "Курс")


class HidePathsTest(unittest.TestCase):
    def test_sent_file_path_is_not_shown(self):
        """26.11 Татьяна English: the reel arrives, the server path does not."""
        f = "/root/grok-team/editor/materials/out/ceh-v2.mp4"
        text = f"Готово, ролик собран:\n{f}\n\nОбложка как в прошлых роликах."
        out = gb.hide_paths(text, [f, "materials/out/ceh-v2.mp4"])
        self.assertNotIn("/root/", out)
        self.assertIn("Готово, ролик собран", out)
        self.assertIn("Обложка как в прошлых роликах.", out)
        self.assertEqual(gb.hide_paths(f"`{f}`", [f]), "")

    def test_paths_past_the_old_cap_of_five_are_hidden(self):
        """11.12 Татьяна English: 4 reels plus frames. The first 5 were hidden, the reels stayed as addresses."""
        with tempfile.TemporaryDirectory() as d:
            names = ["01.mp4", "02.mp4", "03.mp4", "04.mp4", "a.jpg", "b.jpg", "c.jpg", "d.jpg"]
            paths = []
            for name in names:
                p = os.path.join(d, name)
                with open(p, "wb") as fh:
                    fh.write(b"x")
                paths.append(p)
            text = "Готово\n" + "\n".join(paths)
            mentioned = gb.files_in(text, d)
            self.assertEqual(len(mentioned), 8)
            self.assertEqual([os.path.basename(p) for p in gb.files_to_send(mentioned)],
                             ["01.mp4", "02.mp4", "03.mp4", "04.mp4"])
            out = gb.hide_paths(text, mentioned)
            self.assertNotIn(".mp4", out)
            self.assertNotIn(".jpg", out)
            self.assertIn("Готово", out)


class FitVideoTest(unittest.TestCase):
    def test_too_big_reel_is_shrunk_not_dropped(self):
        """26.11 Татьяна English: a 77 MB reel never reached Telegram (bot limit 50 MB)."""
        import shutil, subprocess as sp
        if not shutil.which("ffmpeg"):
            self.skipTest("no ffmpeg")
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "reel.mp4")
            sp.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=1080x1920:rate=30", "-f", "lavfi",
                    "-i", "sine", "-t", "6", "-c:v", "libx264", "-b:v", "20M", "-c:a", "aac", src], check=True)
            old = gb.TG_FILE_MAX
            try:
                gb.TG_FILE_MAX = os.path.getsize(src) // 2      # pretend the limit is half the file
                out = gb.fit_video(src, limit=gb.TG_FILE_MAX - 1000)
                self.assertTrue(out and os.path.getsize(out) <= gb.TG_FILE_MAX, out)
                self.assertTrue(os.path.isfile(src))             # the original stays
                self.assertIn(src, gb.files_in("готово: " + src, d))   # big reels are no longer skipped
            finally:
                gb.TG_FILE_MAX = old


if __name__ == "__main__":
    unittest.main()


class GatherTest(unittest.TestCase):
    """01.12 (Tatyana): photo, then a voice with the task a few seconds later — must be ONE turn, not two."""
    def mk(self, tmp):
        b = gb.Bridge({"TELEGRAM_BOT_TOKEN": "x", "ALLOWED_CHAT": "42, 77", "AGENT_DIR": tmp,
                       "STATE_DIR": os.path.join(tmp, "state")})
        b.send = lambda *a, **k: None
        return b

    def test_photo_waits_for_the_voice_and_merges(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self.mk(tmp)
            old = gb.MEDIA_WAIT
            gb.MEDIA_WAIT = 5
            try:
                threading.Timer(1.5, lambda: b.enqueue("[голосовое, расшифровка] убери фон")).start()
                out = b.gather("[фото: /x.jpg — открой и посмотри]")
            finally:
                gb.MEDIA_WAIT = old
            self.assertIn("[фото: /x.jpg", out)
            self.assertIn("убери фон", out)
            self.assertIn("одна задача", out)
            self.assertEqual(b.queue, [])

    def test_photo_alone_goes_after_the_wait(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self.mk(tmp)
            old = gb.MEDIA_WAIT
            gb.MEDIA_WAIT = 1
            try:
                t0 = time.time()
                out = b.gather("[фото: /x.jpg — открой и посмотри]")
            finally:
                gb.MEDIA_WAIT = old
            self.assertEqual(out, "[фото: /x.jpg — открой и посмотри]")
            self.assertLess(time.time() - t0, 3)

    def test_text_is_not_delayed_and_other_chats_and_kinds_stay(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self.mk(tmp)
            b.queue = [{"kind": "vika", "text": "от партнёра", "chat": "77"}, "ещё"]
            t0 = time.time()
            self.assertEqual(b.gather("задача текстом"), "задача текстом")
            self.assertLess(time.time() - t0, 1)
            self.assertEqual(len(b.queue), 2)
            b.queue = ["вторая"]
            self.assertIn("вторая", b.gather("первая"))
            b.queue = []
            item = {"kind": "remind", "texts": ["x"]}
            self.assertIs(b.gather(item), item)

    def test_media_only(self):
        self.assertTrue(gb.media_only("[альбом: 2 файлов, по порядку]\n[фото: a]\n[фото: b]"))
        self.assertFalse(gb.media_only("[фото: a]\nсделай ярче"))
        self.assertFalse(gb.media_only("[голосовое, расшифровка] привет"))

    def test_bare_screenshots_show_typing_immediately(self):
        """10.12 Vika: a photo with no words sat silent for a minute, so it looked unseen."""
        with tempfile.TemporaryDirectory() as tmp:
            b = self.mk(tmp)
            b.status_bubble = lambda chat=None: 7
            b.typing_loop = lambda *a, **k: None
            stop, mid = b.arm_screen_look("[фото: /x.jpg — открой и посмотри]")
            self.assertEqual(mid, 7)
            self.assertIsNotNone(stop)
            self.assertEqual(b.arm_screen_look("задача текстом"), (None, None))
            self.assertEqual(b.arm_screen_look({"kind": "group", "text": "[фото: /x.jpg]"}), (None, None))
            stop2, mid2 = b.arm_screen_look("[альбом: 2 файлов, по порядку]\n[фото: a]\n[фото: b]")
            self.assertEqual(mid2, 7)
            self.assertIsNotNone(stop2)

    def test_screenshot_during_a_turn_is_acked(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = Fake(tmp)
            b.answering = True
            b.handle({"chat": {"id": 42}, "text": "[фото: /x.jpg — открой и посмотри]"})
            self.assertEqual(b.sent, ["Принял, отвечу после текущего ответа."])


class UploadFailedTest(unittest.TestCase):
    """02.12 Татьяна: 3 of 4 reels «не пришли» silently — the bridge now reads Telegram's answer."""

    def test_ok(self):
        self.assertIsNone(gb.upload_failed('{"ok":true,"result":{}}'))

    def test_error_reason(self):
        self.assertEqual(gb.upload_failed('{"ok":false,"description":"Request Entity Too Large"}'), "Request Entity Too Large")

    def test_no_answer(self):
        self.assertEqual(gb.upload_failed(""), "нет ответа от Телеграма")


class SelfCheckTest(unittest.TestCase):
    """02.12 Vika: «как сделать, чтобы Grok проверял сам за собой» — before a picture or video goes out,
    the bridge sends the agent back once to LOOK at it (video → frames) against the task and its checklists."""

    def _bridge(self, tmp, verdict):
        b = Fake(tmp)
        b.asked = []

        def ask(prompt):
            b.asked.append(prompt)
            return verdict, False
        b.ask = ask
        b.live = lambda *a, **k: None
        return b

    def test_ok_verdict(self):
        for v in ("ОК", "ok", "OK.", "  Ок — всё верно"):
            self.assertTrue(gb.is_ok_verdict(v), v)
        for v in ("", "Нашла ошибку, исправила: ...", "Окно не открылось"):
            self.assertFalse(gb.is_ok_verdict(v), v)

    def test_text_answer_not_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = self._bridge(tmp, "ОК")
            self.assertEqual(b.self_check({"kind": "vika", "text": "привет"}, "Просто текст"), "Просто текст")
            self.assertEqual(b.asked, [])

    def test_picture_checked_and_kept_on_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            pic = os.path.join(tmp, "slide.jpg")
            open(pic, "wb").write(b"x")
            b = self._bridge(tmp, "ОК")
            ans = f"Вот слайд {pic}"
            self.assertEqual(b.self_check({"kind": "vika", "text": "сделай карусель"}, ans), ans)
            self.assertEqual(len(b.asked), 1)
            self.assertIn(pic, b.asked[0])
            self.assertIn("сделай карусель", b.asked[0])

    def test_fixed_answer_replaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            pic = os.path.join(tmp, "slide.jpg")
            open(pic, "wb").write(b"x")
            b = self._bridge(tmp, "Исправила слайд: " + pic)
            out = b.self_check({"kind": "vika", "text": "карусель"}, f"Готово {pic}")
            self.assertTrue(out.startswith("Исправила"))

    def test_short_verdict_without_files_keeps_answer(self):
        # 09.12 Степан: на проверку агент ответил «SEND» вместо «ОК» — мост отправил владельцу «SEND»,
        # а картинки пропали. Исправленный ответ без файлов — не исправление, оставляем исходный.
        with tempfile.TemporaryDirectory() as tmp:
            pic = os.path.join(tmp, "slide.jpg")
            open(pic, "wb").write(b"x")
            for v in ("SEND", "Отправляй", "готово, всё верно", "Да"):
                b = self._bridge(tmp, v)
                self.assertEqual(b.self_check({"kind": "vika", "text": "x"}, f"Готово {pic}"), f"Готово {pic}", v)

    def test_reports_and_group_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            pic = os.path.join(tmp, "slide.jpg")
            open(pic, "wb").write(b"x")
            b = self._bridge(tmp, "ОК")
            for kind in ("report", "group"):
                b.self_check({"kind": kind, "text": "x"}, f"{pic}")
            self.assertEqual(b.asked, [])

    def test_check_failure_keeps_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            pic = os.path.join(tmp, "slide.jpg")
            open(pic, "wb").write(b"x")
            b = Fake(tmp)
            b.live = lambda *a, **k: None

            def boom(prompt):
                raise subprocess.TimeoutExpired("agent", 1)
            b.ask = boom
            self.assertEqual(b.self_check({"kind": "vika", "text": "x"}, f"Готово {pic}"), f"Готово {pic}")

    def test_video_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            vid = os.path.join(tmp, "v.mp4")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10", "-t", "3",
                            "-pix_fmt", "yuv420p", vid], check=True)
            frames = gb.video_frames(vid, os.path.join(tmp, "check"))
            self.assertEqual(len(frames), 3)
            self.assertTrue(all(os.path.getsize(f) > 0 for f in frames))


class OwnerFormsTest(unittest.TestCase):
    """17.12: OWNER_FORMS in <agent>.env was ignored because the bridge only read os.environ at import."""

    def test_bridge_render_uses_env_owner_forms(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = gb.Bridge({"TELEGRAM_BOT_TOKEN": "t", "ALLOWED_CHAT": "1", "AGENT_DIR": tmp,
                           "STATE_DIR": os.path.join(tmp, "state-assistant"),
                           "OWNER_FORMS": "владелец|владельца|владельцу"})
            for item in (
                {"kind": "remind", "texts": ["позвонить"]},
                {"kind": "schedule", "id": 1, "text": "сводка"},
                {"kind": "handoff", "from": "techspec", "text": "проверь"},
                {"kind": "report", "from": "techspec", "text": "готово"},
                {"kind": "room", "text": "привет"},
                {"kind": "group", "text": "вопрос"},
            ):
                out = b.render(item)
                self.assertNotIn("Виктор", out, f"leaked default name in {item['kind']}: {out}")
            self.assertIn("поставил(а) владелец", b.render({"kind": "remind", "texts": ["x"]}))
            self.assertIn("Напомни владельцу", b.render({"kind": "remind", "texts": ["x"]}))
            self.assertIn("по просьбе владельца", b.render({"kind": "handoff", "from": "techspec", "text": "x"}))

    def test_apply_env_exports_owner_forms_and_keys(self):
        old_env = {k: os.environ.get(k) for k in ("OWNER_FORMS", "KIE_API_KEY", "SELF_CHECK")}
        old_t = gb.TIMEOUT
        old_forms = (gb.OWNER_NOM, gb.OWNER_GEN, gb.OWNER_DAT)
        try:
            for k in old_env:
                os.environ.pop(k, None)
            gb.apply_env({"OWNER_FORMS": "Светлана|Светланы|Светлане", "KIE_API_KEY": "k123",
                          "SELF_CHECK": "0", "TURN_TIMEOUT": "2400"})
            self.assertEqual(os.environ.get("OWNER_FORMS"), "Светлана|Светланы|Светлане")
            self.assertEqual(os.environ.get("KIE_API_KEY"), "k123")
            self.assertEqual(os.environ.get("SELF_CHECK"), "0")
            self.assertEqual(gb.TIMEOUT, 2400)
            self.assertEqual((gb.OWNER_NOM, gb.OWNER_GEN, gb.OWNER_DAT), ("Светлана", "Светланы", "Светлане"))
        finally:
            gb.TIMEOUT = old_t
            gb.OWNER_NOM, gb.OWNER_GEN, gb.OWNER_DAT = old_forms
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_tasks_handoff_reads_owner_forms_from_agent_env(self):
        import tasks
        old_base = tasks.BASE
        old_of = os.environ.pop("OWNER_FORMS", None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                tasks.BASE = tmp
                os.makedirs(os.path.join(tmp, "state-assistant"))
                os.makedirs(os.path.join(tmp, "state-techspec"))
                with open(os.path.join(tmp, "assistant.env"), "w", encoding="utf-8") as f:
                    f.write('OWNER_FORMS="владелец|владельца|владельцу"\n')
                res = tasks.handoff("assistant", "techspec", "почини")
                self.assertIn("владельцу", res)
                self.assertNotIn("Виктор", res)
                with open(os.path.join(tmp, "state-assistant", "origin.txt"), "w", encoding="utf-8") as f:
                    f.write("handoff")
                deny = tasks.handoff("assistant", "techspec", "ещё раз")
                self.assertIn("владельца", deny)
                self.assertIn("владельцу", deny)
                self.assertNotIn("Виктор", deny)
        finally:
            tasks.BASE = old_base
            if old_of is not None:
                os.environ["OWNER_FORMS"] = old_of


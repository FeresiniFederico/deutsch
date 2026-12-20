import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.stubs import install_stubs
install_stubs()
import unittest
from types import SimpleNamespace
from tests.test_mode_keyboard import FakeStorage, _handlers

WARNING = "Le registrazioni al servizio sono chiuse momentaneamente"

class GuardStorage(FakeStorage):
    def __init__(self):
        super().__init__(); self.users={1}; self.admins={1}; self.open=True
    def ensure_user(self, chat_id, username=None, first_name=None):
        created=chat_id not in self.users; self.users.add(chat_id); self.registered.append(chat_id); return created
    def is_user_registered(self, chat_id): return chat_id in self.users
    def is_registration_open(self): return self.open
    def set_registration_open(self, open_):
        previous=self.open; self.open=open_; return previous
    def is_admin(self, chat_id): return chat_id in self.admins

def msg(chat_id,text):
    return SimpleNamespace(text=text, chat=SimpleNamespace(id=chat_id),
        from_user=SimpleNamespace(id=chat_id,username=None,first_name="A"))

class RegistrationGuardTests(unittest.TestCase):
    def setUp(self):
        self.storage=GuardStorage(); self.bot,self.captured,_=_handlers(self.storage)
        self.send=self.captured["message"]
    def texts(self):
        return [c.args[1] for c in self.bot.send_message.call_args_list if len(c.args)>1]
    def test_admin_off_blocks_new_not_existing_then_on_reopens(self):
        self.send(msg(1,"/registeroff")); self.assertFalse(self.storage.open)
        self.send(msg(2,"/start")); self.assertNotIn(2,self.storage.users); self.assertIn(WARNING,self.texts())
        self.send(msg(2,"ciao")); self.assertEqual(self.texts().count(WARNING),2)
        self.bot.send_message.reset_mock(); self.send(msg(1,"?"))
        self.assertNotIn(WARNING,self.texts())
        self.send(msg(1,"/registeron")); self.assertTrue(self.storage.open)
        self.send(msg(1,"/registeron")); self.assertTrue(self.storage.open)
        self.assertIn("🔓 Le registrazioni sono già aperte.",self.texts())
    def test_non_admin_cannot_toggle_or_register_via_command(self):
        self.send(msg(2,"/registeroff")); self.assertTrue(self.storage.open); self.assertNotIn(2,self.storage.users)
        self.storage.open=False; self.send(msg(2,"registeron")); self.assertFalse(self.storage.open)
        self.assertIn(WARNING,self.texts())
    def test_callback_new_user_blocked(self):
        self.storage.open=False
        call=SimpleNamespace(id="x",data="ux:lezioni",message=msg(2,""),from_user=SimpleNamespace(id=2))
        for func,fn in self.captured["callbacks"]:
            if func(call): fn(call); break
        self.assertNotIn(2,self.storage.users); self.assertIn(WARNING,self.texts())

if __name__=="__main__": unittest.main()

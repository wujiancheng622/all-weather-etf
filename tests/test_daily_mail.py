import json,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from v12.report import notify

class DailyMailTests(unittest.TestCase):
    def test_existing_smtp_environment_is_authenticated_and_message_is_deduplicated(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);env=root/'mail.env'
            env.write_text('SMTP_SENDER=test@example.invalid\nSMTP_RECEIVER=operator@example.invalid\nSMTP_PASSWORD=offline-only\n',encoding='utf8')
            calls=[]
            class SMTP:
                def __init__(self,*a,**k):pass
                def __enter__(self):return self
                def __exit__(self,*a):pass
                def login(self,user,password):calls.append(('login',user,password))
                def sendmail(self,sender,to,body):calls.append(('send',sender,to))
            settings=dict(enabled=True,env_file=str(env),host='smtp.example.invalid',port=465,subject_prefix='V12模拟')
            payload=dict(execute_date='2026-11-10',status='COMPLETE',mode='daily')
            with patch('smtplib.SMTP_SSL',SMTP):
                self.assertEqual(notify(root/'new-mail-folder',payload,settings),'SENT_OR_ALREADY_RECORDED')
                notify(root/'new-mail-folder',payload,settings)
            self.assertEqual(calls,[('login','test@example.invalid','offline-only'),('send','test@example.invalid',['operator@example.invalid'])])

    def test_executor_emits_error_only_and_closing_phase_owns_daily_summary(self):
        with tempfile.TemporaryDirectory() as d:
            sent=[];settings=dict(enabled=True,summary_enabled=False,subject_prefix='V12模拟')
            notify(d,dict(execute_date='2026-11-10',status='INCOMPLETE'),settings,deliver=lambda *x:sent.append(x))
            self.assertFalse(sent)
            notify(d,dict(execute_date='2026-11-10',status='STOPPED'),settings,deliver=lambda *x:sent.append(x))
            self.assertEqual(len(sent),1);self.assertIn('error',sent[0][0])

    def test_failed_mail_is_not_recorded_as_successful(self):
        with tempfile.TemporaryDirectory() as d:
            def fail(*a):raise RuntimeError('offline injected send failure')
            result=notify(d,dict(execute_date='2026-11-10',status='COMPLETE'),dict(enabled=True),deliver=fail)
            self.assertEqual(result,'UNCONFIRMED')
            marker=json.loads(next(Path(d).glob('mail-*.json')).read_text(encoding='utf8'))
            self.assertEqual(marker['status'],'UNCONFIRMED')
            self.assertEqual(notify(d,dict(execute_date='2026-11-10',status='COMPLETE'),dict(enabled=True),deliver=fail),'UNCONFIRMED')

if __name__=='__main__':unittest.main()

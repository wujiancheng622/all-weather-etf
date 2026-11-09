"""An already-public Monday-dated notice stays blocked until explicit review."""
from datetime import datetime,timedelta
from pathlib import Path
import tempfile,unittest
from v12 import announcements as ann
from v12.config import CODES
from v12.events import CN
from test_notices_and_plan import PublicSource

NOW=datetime(2026,11,8,20,tzinfo=CN);REF='2026-11-06';A=CODES['nasdaq']
class NoticeDateTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.path=Path(tmp.name)/'notices.json'
        self.src=PublicSource();self.src.rows[A].append(dict(FUNDCODE=A[:6],ID='future-date',TITLE='停复牌公告',PUBLISHDATE='2026-11-09'))
    def scan(self,now=NOW):return ann.scan(self.path,REF,'2026-11-04',self.src.fetch,now)
    def record(self,state,available):
        return dict(revision=next(iter(state['pending'])),decision='exclude',official_source='https://fund.example/issuer_notice.pdf',
                    note='Already publicly readable; no dividend/split. Halt terms retained separately.',public_available_at=available)
    def test_date_is_preserved_and_planning_blocked_before_review(self):
        state=self.scan();self.assertEqual(len(state['pending']),1)
        pending=next(iter(state['pending'].values()));self.assertEqual(pending['item']['date'],'2026-11-09')
        self.assertTrue(pending['publication_date_review'])
        with self.assertRaises(ValueError):ann.reviewed_actions(state,REF,NOW)
    def test_explicit_available_review_allows_current_time_not_past(self):
        state=self.scan();review_time=NOW+timedelta(minutes=1)
        ann.review(self.path,[self.record(state,review_time.isoformat())],review_time)
        reviewed=ann.read(self.path);self.assertFalse(reviewed['pending'])
        self.assertEqual(ann.reviewed_actions(reviewed,REF,review_time),[])
        with self.assertRaises(ValueError):ann.reviewed_actions(reviewed,REF,NOW)
        again=self.scan(NOW+timedelta(minutes=2));self.assertFalse(again['pending'])
    def test_no_review_timestamp_cannot_clear_pending(self):
        state=self.scan();record=self.record(state,None)
        with self.assertRaises(ValueError):ann.review(self.path,[record],NOW)
        self.assertTrue(ann.read(self.path)['pending'])
    def test_availability_cannot_be_backdated_or_future(self):
        state=self.scan()
        for stamp in [(NOW-timedelta(seconds=1)).isoformat(),(NOW+timedelta(seconds=1)).isoformat()]:
            with self.subTest(stamp=stamp),self.assertRaises(ValueError):ann.review(self.path,[self.record(state,stamp)],NOW)
    def test_revision_change_requires_new_review(self):
        state=self.scan();ann.review(self.path,[self.record(state,NOW.isoformat())],NOW)
        self.src.rows[A][-1]['TITLE']='停复牌公告修订'
        revised=self.scan(NOW+timedelta(minutes=1));self.assertTrue(revised['pending'])

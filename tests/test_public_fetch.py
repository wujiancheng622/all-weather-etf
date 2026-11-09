import ssl,unittest
from http.client import IncompleteRead
from unittest.mock import patch
from urllib.error import URLError
from v12.announcements import fetch_public

URL='https://api.fund.eastmoney.com/f10/JJGG?fundcode=510300'
class Response:
    def __init__(self,body,expected):self.body=body;self.headers={'Content-Length':str(expected)}
    def read(self,*a):return self.body
    def __enter__(self):return self
    def __exit__(self,*a):pass

class PublicFetchTests(unittest.TestCase):
    def test_truncated_response_retried_and_only_complete_body_returned(self):
        with patch('v12.announcements.urlopen',side_effect=[Response(b'bad',10),Response(b'abcdefghij',10)]) as opened,\
             patch('v12.announcements.wallclock.sleep'):
            self.assertEqual(fetch_public(URL),b'abcdefghij');self.assertEqual(opened.call_count,2)

    def test_persistent_truncation_still_fails_closed(self):
        with patch('v12.announcements.urlopen',side_effect=lambda *a,**k:Response(b'bad',10)) as opened,\
             patch('v12.announcements.wallclock.sleep'):
            with self.assertRaises(IncompleteRead):fetch_public(URL)
            self.assertEqual(opened.call_count,3)

    def test_hostname_verification_is_never_bypassed_or_silently_retried(self):
        error=URLError(ssl.SSLCertVerificationError(1,'offline hostname mismatch'))
        with patch('v12.announcements.urlopen',side_effect=error) as opened,patch('v12.announcements.wallclock.sleep') as slept:
            with self.assertRaises(URLError):fetch_public(URL)
            self.assertEqual(opened.call_count,1);slept.assert_not_called()

if __name__=='__main__':unittest.main()

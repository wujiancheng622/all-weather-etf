import json,unittest
from decimal import Decimal
from unittest.mock import Mock,patch
from urllib.parse import parse_qs,urlsplit
from scripts.capture_sim_close import final_close_price
from v12.publish import history_bars

class ClosingHistoryRefreshTests(unittest.TestCase):
    def test_refresh_requested_and_valid_final_price_used(self):
        fetch=Mock(return_value=[{'time':1794240000000,'close':4.135,'volume':12031067}])
        self.assertEqual(final_close_price('510300.SH','2026-11-10',fetch),Decimal('4.135'))
        fetch.assert_called_once_with('510300.SH','2026-11-10','2026-11-10',download=True)

    def test_persistent_placeholder_is_not_accepted(self):
        fetch=Mock(return_value=[{'time':1794240000000,'close':4.13,'volume':0}])
        with self.assertRaisesRegex(ValueError,'510300.SH.*still invalid'):
            final_close_price('510300.SH','2026-11-10',fetch)

    def test_wrong_day_is_not_accepted_after_refresh(self):
        fetch=Mock(return_value=[{'time':1794240000000,'close':4.135,'volume':100}])
        with self.assertRaisesRegex(ValueError,'dated incorrectly'):
            final_close_price('510300.SH','2026-11-11',fetch)

    def test_download_option_reaches_market_only_get(self):
        response=Mock(status=200)
        response.read.return_value=json.dumps({'stock_code':'510300.SH','dividend_type':'none','fill_data':False,'bars':[]}).encode()
        connection=Mock();connection.getresponse.return_value=response
        with patch('v12.publish.http.client.HTTPConnection',return_value=connection) as create:
            history_bars('510300.SH','2026-11-10','2026-11-10',download=True)
        create.assert_called_once_with('127.0.0.1',8002,timeout=30)
        method,path=connection.request.call_args.args
        self.assertEqual(method,'GET')
        params=parse_qs(urlsplit(path).query)
        self.assertEqual(params['download'],['true'])
        self.assertEqual(params['subscribe'],['false'])
        self.assertEqual(params['fill_data'],['false'])

if __name__=='__main__':unittest.main()

"""Two consecutive synthetic sessions through the actual planner/executor.

No native gateway, network, real account, live clock, or published live plan.
"""
from datetime import datetime,time
from decimal import Decimal as D
from pathlib import Path
import tempfile,unittest
import pandas as pd
from v12.announcements import scan
from v12.events import CN
from v12.execute import execute
from v12.publish import prepare_market,build_plan,publish
from test_gateway_sim import Sim,Clock,A
from test_notices_and_plan import PublicSource


class DailyCycleTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup);self.root=Path(tmp.name)
        self.calendar=pd.bdate_range(end='2026-11-06',periods=66).strftime('%Y-%m-%d').tolist()
        self.settings={'start':'2026-11-05','calendar':self.calendar}
        self.clock=Clock();self.sim=Sim(self.clock,{A:-1500})
        self.source=PublicSource();self.notices=self.root/'notices.json'

    def bars(self,code,first,last):
        result=[]
        for i,day in enumerate(self.calendar):
            if not first<=day<=last:continue
            close=5.0 if day in ('2026-11-04','2026-11-05') or i%2 else 5.04
            result.append(dict(time=int(datetime.combine(datetime.fromisoformat(day).date(),time(15),CN).timestamp()*1000),
                               open=close,close=close,low=close,high=close,
                               preClose=result[-1]["close"] if result else close,volume=10000))
        return result

    def nightly(self,reference,day):
        instant=datetime.fromisoformat(reference+'T18:00:00+08:00')
        state=scan(self.notices,reference,'2026-11-03',self.source.fetch,instant)
        folder=self.root/('inputs_'+day)
        prepare_market(self.settings,state,day,folder,fetch=self.bars,now=instant)
        view=self.sim.view();view['broker_observation_at']=datetime.fromisoformat(reference+'T15:05:00+08:00').timestamp()
        return folder,state,view,instant

    def run_day(self,day,plan):
        path=self.root/('plan_'+day+'.json');publish(path,plan)
        self.clock.time=datetime.fromisoformat(day+'T09:30:05+08:00')
        return execute(path,self.root/'execution',lambda:self.sim.client(),mode='send',
                       notices=self.notices,now=self.clock.now,sleep=self.clock.sleep)

    def test_next_session_carries_actual_holdings_fees_and_nav_without_reopening(self):
        folder,state,view,instant=self.nightly('2026-11-04','2026-11-05')
        first=self.run_day('2026-11-05',build_plan(folder,state,view,instant))
        self.assertEqual(first['status'],'COMPLETE')
        quantities=self.sim.q.copy();cash=self.sim.cash;count=len(self.sim.submitted)
        self.assertGreater(count,0)
        folder,state,view,instant=self.nightly('2026-11-05','2026-11-06')
        plan=build_plan(folder,state,view,instant)
        self.assertEqual(plan['reference_shares'],quantities)
        self.assertEqual(D(plan['reference_nav']),cash+5*sum(quantities.values()))
        self.assertLess(D(plan['reference_nav']),D(500000)) # previous day's fees remain spent
        self.assertTrue(all(side=='HOLD' for side in plan['sides'].values()))
        second=self.run_day('2026-11-06',plan)
        self.assertEqual(second['status'],'COMPLETE')
        self.assertEqual(second['reconciliation']['status'],'RECONCILED')
        self.assertEqual((self.sim.cash,self.sim.q),(cash,quantities))
        self.assertEqual(len(self.sim.submitted),count) # daily check does not force daily trades

    def test_unsettled_close_and_stale_observation_cannot_become_next_day_plan(self):
        self.sim.reported_reserve=100
        folder,state,view,instant=self.nightly('2026-11-04','2026-11-05')
        with self.assertRaisesRegex(ValueError,'Closing account not reconciled'):
            build_plan(folder,state,view,instant)
        self.sim.reported_reserve=0
        view=self.sim.view();view['broker_observation_at']=datetime.fromisoformat('2026-11-04T14:59:59+08:00').timestamp()
        with self.assertRaisesRegex(ValueError,'completed closing observation'):
            build_plan(folder,state,view,instant)
        self.assertFalse(self.sim.submitted)


if __name__=='__main__':unittest.main()

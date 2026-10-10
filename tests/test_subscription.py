import unittest
from cumulative_agent.subscription import plan


def limits(weekly=30, short=20, timeleft=86400, shortleft=3600):
    return {'primary':{'usedPercent':short,'windowDurationMins':300,'resetsAt':1000+shortleft},
            'secondary':{'usedPercent':weekly,'windowDurationMins':10080,'resetsAt':1000+timeleft}}

class AllocationTests(unittest.TestCase):
    def test_personal_use_does_not_consume_agent_allocation(self):
        l=limits(weekly=70)
        self.assertTrue(plan(l,{'reset':87400,'consumed':0},1000)['allowed'])
    def test_agent_twenty_percent_stop(self):
        l=limits()
        p=plan(l,{'reset':87400,'consumed':20},1000)
        self.assertFalse(p['allowed'])
    def test_unknown_limits_stop(self):
        self.assertFalse(plan({}, {}, 1000)['allowed'])
        self.assertFalse(plan({'primary':limits()['primary']}, {}, 1000)['allowed'])
    def test_expired_observation_stop(self):
        self.assertFalse(plan(limits(shortleft=-1),{},1000)['allowed'])
    def test_short_exhaustion_stops_even_in_late_mode(self):
        self.assertFalse(plan(limits(timeleft=600,short=100),{},1000)['allowed'])
    def test_last_hours_release_allocation(self):
        self.assertTrue(plan(limits(timeleft=3600),{'reset':4600,'consumed':20},1000)['allowed'])
    def test_one_percent_reserve(self):
        self.assertFalse(plan(limits(weekly=99,timeleft=600),{},1000)['allowed'])
    def test_new_week_resets_allocation_and_late_latch(self):
        p=plan(limits(),{'reset':1,'consumed':100,'late':True},1000)
        self.assertTrue(p['allowed'])
        self.assertEqual('normal',p['mode'])
    def test_forecast_includes_short_window_waits(self):
        samples=[{'weekly':1,'short':10,'seconds':60} for _ in range(4)]
        p=plan(limits(short=90),{'samples':samples},1000)
        self.assertGreater(p['forecast_seconds'],5*3600)
        self.assertLess(p['start_at'],87400-5*3600)
    def test_forecast_can_start_later_than_five_hours(self):
        samples=[{'weekly':10,'short':10,'seconds':60} for _ in range(4)]
        p=plan(limits(short=0),{'samples':samples},1000)
        self.assertGreater(p['start_at'],87400-5*3600)
    def test_large_task_keeps_allocation_buffer(self):
        samples=[{'weekly':3,'short':10,'seconds':60} for _ in range(4)]
        self.assertFalse(plan(limits(timeleft=6*86400),{'reset':519400,'consumed':18,'samples':samples},1000)['allowed'])

class ObservationTests(unittest.TestCase):
    def setUp(self):
        from cumulative_agent.repository import Repository
        from cumulative_agent.config import Settings
        from cumulative_agent.codex_provider import CodexProvider
        self.repo=Repository(':memory:')
        self.provider=CodexProvider(self.repo,Settings())
    def tearDown(self):self.repo.close()
    def test_reset_timestamp_rounding_does_not_restore_allocation(self):
        import time
        l=limits(timeleft=86400);delta=time.time()-1000
        for k in ('primary','secondary'):l[k]['resetsAt']+=delta
        self.provider._observe({'rateLimits':l})
        state=self.repo.get_setting('codex_allocation');state['consumed']=20;self.repo.set_setting('codex_allocation',state)
        l['secondary']['resetsAt']+=1
        self.provider._observe({'rateLimits':l})
        self.assertEqual(20,self.repo.get_setting('codex_allocation')['consumed'])
    def test_real_reset_restores_allocation(self):
        import time
        l=limits();delta=time.time()-1000
        for k in ('primary','secondary'):l[k]['resetsAt']+=delta
        self.provider._observe({'rateLimits':l})
        state=self.repo.get_setting('codex_allocation');state['consumed']=20;state['late']=True;self.repo.set_setting('codex_allocation',state)
        l['secondary']['resetsAt']+=7*86400
        self.provider._observe({'rateLimits':l})
        self.assertEqual(0,self.repo.get_setting('codex_allocation')['consumed'])
        self.assertFalse(self.repo.get_setting('codex_allocation')['late'])
    def test_account_metadata_is_not_stored(self):
        import json
        self.provider._observe({'accountId':'private-id','rateLimitResetCredits':{'secret':'private-credit'},'rateLimits':limits()})
        payload=self.repo.one("SELECT payload FROM resource_observations WHERE provider='chatgpt_codex'")['payload']
        self.assertNotIn('private-id',payload)
        self.assertNotIn('private-credit',payload)

    def test_usage_charge_follows_window_duration_when_provider_reorders_windows(self):
        before=limits(weekly=20,short=30)
        after=limits(weekly=23,short=34)
        before['primary'],before['secondary']=before['secondary'],before['primary']
        after['primary'],after['secondary']=after['secondary'],after['primary']
        self.provider._record_turn_usage(before,after,45)
        state=self.repo.get_setting('codex_allocation')
        self.assertEqual(state['consumed'],3)
        self.assertEqual(state['samples'][-1],{'weekly':3,'short':4,'seconds':45})

    def test_usage_charge_spanning_long_reset_is_not_lost(self):
        before=limits(weekly=90,short=30)
        after=limits(weekly=2,short=34)
        after['secondary']['resetsAt']+=7*86400
        self.provider._record_turn_usage(before,after,50)
        self.assertEqual(self.repo.get_setting('codex_allocation')['consumed'],2)

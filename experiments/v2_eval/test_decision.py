"""Chosen historical patterns + synthetic edge cases; inputs are curated facts, not LLM output."""
import unittest
from dataclasses import replace
from datetime import date
from decision import Fact, DecisionEngine, Verdict as V

D=date(2026,12,26)
cold=Fact(("weather","deqing","cold","2026-12-25/27"),True,True,True,True,
          "official_warning",severity=2,action="adjust_outdoor_plan",scope="deqing",
          evidence="official warning event")
job=Fact(("job","school-a","english","2027-round1"), True, True, True, True,
         "recruitment",action="apply",deadline=date(2027,1,10),scope="deqing",
         evidence="synthetic eligible recruitment notice")
exam=Fact(("exam","zhejiang","ruankao","2027-spring"), True, True, True, True,
          "registration",action="register",deadline=date(2027,3,1),scope="zhejiang",
          evidence="synthetic valid registration window")

# Synthetic scenario inspired by the user's confirmed interest; not a live ticket notice.
ride=Fact(("experience","rail-trial","deqing","2027-holiday"),True,True,True,False,
          "family_experience",action="reserve",deadline=date(2026,12,29),
          scope="deqing",evidence="synthetic official booking notice",
          benefit_or_risk="family rail ride",opportunity=True,time_sensitive=True)

class DecisionTest(unittest.TestCase):
    def setUp(self): self.e=DecisionEngine()
    def test_local_official_warning(self): self.assertEqual(self.e.decide(cold,D),V.ALERT)
    def test_repost_no_new_fact(self):
        self.e.decide(cold,D)
        self.assertEqual(self.e.decide(replace(cold,evidence="other verified publication of same event"),D),V.MERGE)
    def test_escalation(self):
        self.e.decide(cold,D)
        self.assertEqual(self.e.decide(replace(cold,severity=3),D),V.ALERT)
    def test_deescalation_not_repeat_alert(self):
        self.e.decide(cold,D)
        self.assertEqual(self.e.decide(replace(cold,severity=1),D),V.MERGE)
    def test_next_cold_event(self):
        self.e.decide(cold,D)
        self.assertEqual(self.e.decide(replace(cold,key=("weather","deqing","cold","2027-01-01/02")),D),V.ALERT)
    def test_neighbor_warning(self): self.assertEqual(self.e.decide(replace(cold,relevant=False,scope="anji"),D),V.IGNORE)
    def test_general_weather_forecast(self): self.assertEqual(self.e.decide(replace(cold,kind="routine_forecast"),D),V.DIGEST)
    def test_unverified_hot_search(self): self.assertEqual(self.e.decide(replace(cold,verified=False),D),V.VERIFY)
    def test_general_flu_knowledge(self): self.assertEqual(self.e.decide(replace(cold,kind="general_knowledge",verified=False),D),V.IGNORE)
    def test_national_weekly_report_without_detail(self):
        self.assertEqual(self.e.decide(Fact(("health","flu","china","2026-w51"),False,None,None,False,kind="surveillance",evidence="title only"),D),V.VERIFY)
    def test_generic_job_portal(self): self.assertEqual(self.e.decide(replace(job,kind="portal"),D),V.IGNORE)
    def test_future_job(self): self.assertEqual(self.e.decide(job,D),V.ALERT)
    def test_job_unknown_fit(self): self.assertEqual(self.e.decide(replace(job,relevant=None),D),V.VERIFY)
    def test_new_school_same_job_title(self):
        self.e.decide(job,D)
        self.assertEqual(self.e.decide(replace(job,key=("job","school-b","english","2027-round1")),D),V.ALERT)
    def test_ended_application(self): self.assertEqual(self.e.decide(replace(job,deadline=date(2026,12,25)),D),V.IGNORE)
    def test_open_exam(self): self.assertEqual(self.e.decide(exam,D),V.ALERT)
    def test_closed_exam_window(self): self.assertEqual(self.e.decide(replace(exam,status="closed"),D),V.IGNORE)
    def test_changed_deadline(self):
        self.e.decide(exam,D)
        self.assertEqual(self.e.decide(replace(exam,deadline=date(2027,3,5)),D),V.ALERT)
    def test_prior_unverified_does_not_suppress(self):
        self.e.decide(replace(exam,verified=False),D)
        self.assertEqual(self.e.decide(exam,D),V.ALERT)
    def test_missing_evidence(self): self.assertEqual(self.e.decide(replace(exam,evidence=""),D),V.VERIFY)
    def test_missing_event_identity(self): self.assertEqual(self.e.decide(replace(exam,key=()),D),V.VERIFY)
    def test_no_action_required(self): self.assertEqual(self.e.decide(replace(exam,actionable=False),D),V.TRACK)
    def test_event_cancelled(self):
        self.e.decide(exam,D)
        self.assertEqual(self.e.decide(replace(exam,status="cancelled"),D),V.TRACK)
    def test_unrelated_same_word(self):
        self.e.decide(exam,D)
        self.assertEqual(self.e.decide(Fact(("policy","insurance","zhejiang","2027"),True,True,True,True,"benefit",action="apply",evidence="synthetic official benefit",scope="deqing"),D),V.ALERT)
    def test_title_only_local_transit(self):
        self.assertEqual(self.e.decide(Fact(("transport","unknown","deqing","2026-12"),False,None,None,False,"transport_change",evidence="title only"),D),V.VERIFY)

    def test_optional_limited_rail_experience(self):
        self.assertEqual(self.e.decide(ride,D),V.NOTICE)
    def test_repeat_rail_ticket_news(self):
        self.e.decide(ride,D)
        self.assertEqual(self.e.decide(replace(ride,evidence="same offer, repost"),D),V.MERGE)
    def test_new_booking_round(self):
        self.e.decide(ride,D)
        self.assertEqual(self.e.decide(replace(ride,key=("experience","rail-trial","deqing","2027-holiday-round2")),D),V.NOTICE)
    def test_optional_ordinary_activity(self):
        self.assertEqual(self.e.decide(replace(ride,time_sensitive=False,deadline=None),D),V.DIGEST)
    def test_ordinary_activity_not_repeated(self):
        event=replace(ride,time_sensitive=False,deadline=None)
        self.e.decide(event,D)
        self.assertEqual(self.e.decide(event,D),V.MERGE)
    def test_unknown_ticket_channel(self):
        self.assertEqual(self.e.decide(replace(ride,action="",verified=False),D),V.VERIFY)
    def test_expired_ticket_booking(self):
        self.assertEqual(self.e.decide(replace(ride,deadline=date(2026,12,25)),D),V.IGNORE)
    def test_booking_opportunity_becomes_due(self):
        event=replace(ride,time_sensitive=False,deadline=date(2027,1,4))
        self.assertEqual(self.e.decide(event,D),V.DIGEST)
        self.assertEqual(self.e.decide(event,date(2026,12,28)),V.NOTICE)
        self.assertEqual(self.e.decide(event,date(2026,12,29)),V.MERGE)

if __name__ == "__main__": unittest.main()

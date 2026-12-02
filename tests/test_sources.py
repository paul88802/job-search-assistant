"""More official sources: five more hiring platforms and three remote job sites.

Samples are shaped like the real responses (checked against the live APIs on 2026-12-02);
every request goes through an injected `get`, so these tests run offline.
"""

import json
import urllib.error
from datetime import date

import pytest

from job_analyzer import live
from job_analyzer.models import Place
from job_analyzer.profile import Profile
from job_analyzer.search import (
    SearchBatch,
    SearchResult,
    board_from_url,
    location_ok,
    merge_batches,
    posting_key,
)

HOME = ["brussels", "belgium"]

SMARTRECRUITERS_LIST = {"offset": 0, "limit": 100, "totalFound": 2, "content": [
    {"id": "744000141221189", "name": "DevOps and Cloud Engineer", "company": {"name": "Acme Corp"},
     "releasedDate": "2026-11-28T10:00:00.000Z",
     "location": {"city": "Brussels", "country": "be", "remote": False, "hybrid": True,
                  "fullLocation": "Brussels, Brussels-Capital, Belgium"}},
    {"id": "744000000000001", "name": "Accountant", "company": {"name": "Acme Corp"},
     "releasedDate": "2026-11-28T10:00:00.000Z", "location": {"fullLocation": "Brussels, Belgium"}}]}
SMARTRECRUITERS_DETAIL = {"jobAd": {"sections": {
    "jobDescription": {"title": "Job Description", "text": "<p>Run <b>AWS</b> and Terraform</p>"},
    "qualifications": {"title": "Qualifications", "text": "<ul><li>Datadog</li></ul>"}}}}
WORKABLE = {"name": "Acme Corp", "jobs": [
    {"title": "Cloud Engineer", "shortcode": "FBA34036DC", "telecommuting": False,
     "published_on": "2026-12-01", "created_at": "2026-11-20", "country": "Belgium", "city": "Brussels",
     "locations": [{"country": "Belgium", "city": "Brussels", "hidden": False}], "description": "<p>AWS</p>"}]}
RECRUITEE = {"offers": [
    {"title": "DevOps Engineer", "careers_url": "https://acme.recruitee.com/o/devops-engineer", "status": "published",
     "published_at": "2026-11-24 12:01:35 UTC", "location": "Brussels, Belgium", "remote": False, "hybrid": True,
     "company_name": "Acme Corp", "description": "<p>Kubernetes</p>", "requirements": "<p>Terraform</p>"},
    {"title": "Old SRE", "careers_url": "https://acme.recruitee.com/o/old", "status": "closed"}]}
TEAMTAILOR = b"""<?xml version="1.0"?><rss version="2.0" xmlns:tt="https://teamtailor.com/locations"><channel>
<title>Acme Corp</title><item><title>DevOps Engineer</title><description>&lt;p&gt;AWS&lt;/p&gt;</description>
<pubDate>Tue, 10 Nov 2026 15:44:56 +0000</pubDate><link>https://acme.teamtailor.com/jobs/8700239-devops-engineer</link>
<remoteStatus>hybrid</remoteStatus><tt:locations><tt:location><tt:city>Lisbon</tt:city><tt:country>Portugal</tt:country>
</tt:location></tt:locations></item></channel></rss>"""
PERSONIO = b"""<?xml version="1.0" encoding="UTF-8"?><workzag-jobs><position><id>2908898</id>
<subcompany>Acme Corp</subcompany><office>Brussels</office><additionalOffices><office>Ghent</office></additionalOffices>
<name>Site Reliability Engineer</name><jobDescriptions><jobDescription><name>The role</name>
<value>&lt;p&gt;Prometheus&lt;/p&gt;</value></jobDescription></jobDescriptions>
<createdAt>2026-11-26T16:55:38+00:00</createdAt></position></workzag-jobs>"""
REMOTIVE = {"0-legal-notice": "link back", "jobs": [
    {"url": "https://remotive.com/remote-jobs/devops/sre-1", "title": "Site Reliability Engineer",
     "company_name": "Acme Corp", "candidate_required_location": "Europe, Romania",
     "publication_date": "2026-11-30T12:00:00", "description": "<p>AWS</p>"},
    {"url": "https://remotive.com/remote-jobs/devops/sre-2", "title": "DevOps Engineer",
     "company_name": "Acme Corp", "candidate_required_location": "USA Only",
     "publication_date": "2026-11-30T12:00:00", "description": ""}]}
HIMALAYAS = {"jobs": [
    {"title": "Cloud Engineer", "companyName": "Acme Corp", "locationRestrictions": ["Belgium", "Netherlands"],
     "pubDate": 1794317072, "guid": "https://himalayas.app/companies/acme/jobs/cloud-engineer",
     "applicationLink": "https://himalayas.app/companies/acme/jobs/cloud-engineer?utm_source=api",
     "description": "<p>Terraform</p>"}]}
JOBICY = {"jobs": [
    {"url": "https://jobicy.com/jobs/1-senior-sre", "jobTitle": "Senior SRE &amp; Platform", "companyName": "Acme Corp",
     "jobGeo": "Anywhere", "pubDate": "2026-11-30T03:31:08+00:00", "jobDescription": "<p>Grafana</p>"}]}


def fake_get(url: str) -> bytes:
    if "smartrecruiters.com" in url:
        return json.dumps(SMARTRECRUITERS_DETAIL if url.rstrip("/").split("/")[-1].isdigit()
                          else SMARTRECRUITERS_LIST).encode()
    for marker, payload in (("workable.com", WORKABLE), ("recruitee.com", RECRUITEE), ("remotive.com", REMOTIVE),
                            ("himalayas.app", HIMALAYAS), ("jobicy.com", JOBICY)):
        if marker in url:
            return json.dumps(payload).encode()
    if "teamtailor.com" in url:
        return TEAMTAILOR
    if "jobs.personio.de" in url:
        return PERSONIO
    raise OSError(f"unexpected URL {url}")


# --- each platform, parsed ---

def test_smartrecruiters_fetches_text_only_for_wanted_titles():
    calls = []
    def get(url):
        calls.append(url)
        return fake_get(url)
    jobs = live.fetch_smartrecruiters("AcmeCorp", get, want=lambda t: "Engineer" in t)
    sre = jobs[0]
    assert sre.url == "https://jobs.smartrecruiters.com/AcmeCorp/744000141221189"
    assert sre.location == "Brussels, Brussels-Capital, Belgium (hybrid)" and sre.posted_date == "2026-11-28"
    assert "Run AWS and Terraform" in sre.text and "Datadog" in sre.text
    assert jobs[1].text == "" and len(calls) == 2  # list + one detail, not one per posting


def test_workable_uses_the_company_url_form():
    j = live.fetch_workable("acme-corp", fake_get)[0]
    assert j.url == "https://apply.workable.com/acme-corp/j/FBA34036DC"
    assert j.location == "Brussels, Belgium" and j.posted_date == "2026-12-01" and j.text == "AWS"


def test_recruitee_skips_unpublished_and_reads_its_dates():
    jobs = live.fetch_recruitee("acme", fake_get)
    assert [j.title for j in jobs] == ["DevOps Engineer"]
    assert jobs[0].posted_date == "2026-11-24" and jobs[0].location == "Brussels, Belgium (hybrid)"
    assert "Kubernetes" in jobs[0].text and "Terraform" in jobs[0].text


def test_teamtailor_rss_with_locations():
    j = live.fetch_teamtailor("acme", fake_get)[0]
    assert j.company == "Acme Corp" and j.location == "Lisbon, Portugal (hybrid)"
    assert not location_ok(j.location, HOME)


def test_personio_falls_back_to_the_com_domain():
    def get(url):
        if ".jobs.personio.de" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
        return PERSONIO
    j = live.fetch_personio("acme", get)[0]
    assert j.url == "https://acme.jobs.personio.com/job/2908898"
    assert j.location == "Brussels; Ghent" and "Prometheus" in j.text


def test_subdomain_tokens_are_checked():
    with pytest.raises(ValueError):
        live.fetch_recruitee("evil.example.com/x?", fake_get)


# --- remote job sites ---

def test_remotive_regions_are_checked_per_place():
    europe, usa = live.fetch_remotive("devops", fake_get)
    assert europe.location == "Remote - Europe; Romania" and location_ok(europe.location, HOME)
    assert not location_ok(usa.location, HOME)
    assert europe.site == "remotive.com"  # their terms: credit Remotive and link to its page


def test_himalayas_lists_the_countries_it_hires_from():
    j = live.fetch_himalayas("Cloud Engineer", fake_get, "Belgium")[0]
    assert j.location == "Remote - Belgium; Netherlands" and location_ok(j.location, HOME)
    assert j.url == "https://himalayas.app/companies/acme/jobs/cloud-engineer"


def test_jobicy_unescapes_titles():
    j = live.fetch_jobicy("devops", fake_get)[0]
    assert j.title == "Senior SRE & Platform" and j.location == "Anywhere"


def test_search_queries_from_titles():
    p = Profile(target_titles=["Cloud Engineer (AWS)", "Observability / Monitoring Engineer"])
    assert live.search_queries(p) == ["Cloud Engineer", "Observability Engineer", "Monitoring Engineer"]


# --- boards are recognized in links, and the same posting matches across URL spellings ---

def test_new_platforms_are_recognized_as_boards():
    assert board_from_url("https://jobs.smartrecruiters.com/AcmeCorp/744000141221189-devops") == "smartrecruiters:AcmeCorp"
    assert board_from_url("https://apply.workable.com/acme-corp/j/FBA34036DC/") == "workable:acme-corp"
    assert board_from_url("https://apply.workable.com/j/FBA34036DC") is None  # no company in the link
    assert board_from_url("https://acme.recruitee.com/o/devops") == "recruitee:acme"
    assert board_from_url("https://acme.teamtailor.com/jobs/1-sre") == "teamtailor:acme"
    assert board_from_url("https://acme.jobs.personio.com/job/2") == "personio:acme"
    assert board_from_url("https://www.teamtailor.com/jobs/1") is None


def test_posting_key_ignores_slugs_and_query_strings():
    assert posting_key("https://jobs.smartrecruiters.com/AcmeCorp/744000141221189-devops-and-cloud") == \
        posting_key("https://jobs.smartrecruiters.com/acmecorp/744000141221189")
    assert posting_key("https://acme.jobs.personio.de/job/2908898?language=en&display=en") == "personio:acme/2908898"
    assert posting_key("https://job-boards.eu.greenhouse.io/acme/jobs/123?gh_src=x") == \
        posting_key("https://boards.greenhouse.io/acme/jobs/123")


def test_search_hit_with_another_url_spelling_is_not_marked_closed():
    hit = SearchResult(url="https://jobs.smartrecruiters.com/AcmeCorp/744000141221189-devops-and-cloud-engineer",
                       title="DevOps and Cloud Engineer", company="AcmeCorp", site="smartrecruiters.com", snippet=None)
    official = {"https://jobs.smartrecruiters.com/AcmeCorp/744000141221189": {"location": "Brussels, Belgium",
                                                                           "posted_date": "2026-11-28"}}
    r = merge_batches([SearchBatch(site_group="A", queries=[], errors=[], results=[hit])], set(),
                      places=HOME, today=date(2026, 12, 2), live_boards={"smartrecruiters:AcmeCorp"}, live_urls=official)
    assert len(r.queue) == 1 and r.coverage["stats"]["closed"] == 0
    assert r.queue[0].posted_date == "2026-11-28"


# --- the whole live run with the new sources ---

def test_collect_live_uses_new_boards_and_feeds():
    profile = Profile(target_titles=["Site Reliability Engineer", "DevOps Engineer", "Cloud Engineer (AWS)"],
                      locations=[Place(city="Brussels", country="Belgium")],
                      live_feeds=["remotive:devops", "himalayas", "jobicy:devops"])
    r = live.collect_live(profile, ["smartrecruiters:AcmeCorp", "workable:acme-corp", "recruitee:acme",
                                    "teamtailor:acme", "personio:acme"], fake_get, today=date(2026, 12, 2))
    assert not r.batch.errors
    assert {"smartrecruiters:AcmeCorp", "workable:acme-corp", "recruitee:acme"} <= r.boards_ok
    kept = {j.url for j in r.batch.results}
    assert "https://remotive.com/remote-jobs/devops/sre-1" in kept          # open to Europe
    assert "https://remotive.com/remote-jobs/devops/sre-2" not in kept      # USA only
    assert "https://acme.teamtailor.com/jobs/8700239-devops-engineer" not in kept  # Lisbon hybrid
    assert any("himalayas:Cloud Engineer" == q for q in r.batch.queries)
    assert all(text for text in r.texts.values())                          # no empty text files


# --- broader titles without the noise, best matches first ---

def test_other_kinds_of_roles_are_not_relevant():
    terms = live.title_terms(Profile(target_titles=["Platform Engineer", "Infrastructure Engineer"]))
    assert live.relevant("Senior Platform Engineer", terms)
    assert live.relevant("Infrastructure & Automation Engineer", terms)
    assert not live.relevant("Engineering Manager, Platform", terms)
    assert not live.relevant("Principal Full Stack Engineer, AI Platform", terms)
    assert not live.relevant("Senior Design Manager (Infrastructure)", terms)


def test_keyword_hits_counts_whole_words():
    assert live.keyword_hits("We use AWS, Terraform and CI/CD daily", ["AWS", "Terraform", "CI/CD", "Datadog"]) == 3
    assert live.keyword_hits("Lawsuit handling", ["AWS"]) == 0


def test_live_results_deduplicated_and_best_keyword_match_first():
    one = {"jobs": [{"title": "Cloud Engineer", "companyName": "Acme Corp", "locationRestrictions": ["Belgium"],
                     "guid": "https://himalayas.app/companies/acme/jobs/a", "pubDate": 1794317072,
                     "description": "Python only"},
                    {"title": "DevOps Engineer", "companyName": "Acme Corp", "locationRestrictions": ["Belgium"],
                     "guid": "https://himalayas.app/companies/acme/jobs/b", "pubDate": 1794317072,
                     "description": "AWS, Terraform and Datadog"}]}
    profile = Profile(target_titles=["Cloud Engineer", "DevOps Engineer"], keywords=["AWS", "Terraform", "Datadog"],
                      locations=[Place(city="Brussels", country="Belgium")], live_feeds=["himalayas"])
    r = live.collect_live(profile, [], lambda url: json.dumps(one).encode(), today=date(2026, 12, 2))
    urls = [x.url for x in r.batch.results]
    assert urls == ["https://himalayas.app/companies/acme/jobs/b", "https://himalayas.app/companies/acme/jobs/a"]


# --- fixes from a real run ---

def test_eu_hosted_lever_boards_use_the_eu_api():
    assert board_from_url("https://jobs.eu.lever.co/acme/c85e8b79") == "lever-eu:acme"
    assert posting_key("https://jobs.eu.lever.co/acme/c85e8b79") == "lever-eu:acme/c85e8b79"
    calls = []
    def get(url):
        calls.append(url)
        return json.dumps([]).encode()
    profile = Profile(target_titles=["DevOps Engineer"], live_feeds=[])
    live.collect_live(profile, ["lever-eu:acme", "lever:other"], get, today=date(2026, 12, 2))
    assert calls == ["https://api.eu.lever.co/v0/postings/acme?mode=json",
                     "https://api.lever.co/v0/postings/other?mode=json"]


def test_new_run_moves_previous_search_files_aside():
    from job_analyzer import cli, paths
    paths.search_dir().mkdir(parents=True)
    (paths.search_dir() / "linkedin.json").write_text("{}", encoding="utf-8")
    assert cli.do_new_run() == 0
    assert not (paths.search_dir() / "linkedin.json").exists()
    assert len(list((paths.search_dir() / "previous").rglob("linkedin.json"))) == 1
    assert cli.do_new_run() == 0  # nothing left to move: still fine

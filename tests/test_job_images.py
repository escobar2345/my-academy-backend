"""Image picker and freshness window for GET /api/jobs.

Stock-photo HTTP calls are mocked. Nothing in this file needs a live key.
"""

import json
import os
import sys
from datetime import datetime, timezone

import pytest
import requests

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "app", "boi-rsu")))

import job_listings  # noqa: E402


NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


class _Response:
    def __init__(self, status, payload):
        self.status_code = status
        self.ok = 200 <= status < 300
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


@pytest.fixture(autouse=True)
def _isolated_image_cache(monkeypatch):
    job_listings.clear_image_cache()
    monkeypatch.delenv("PEXELS_API_KEY", raising=False)
    monkeypatch.delenv("UNSPLASH_ACCESS_KEY", raising=False)
    yield
    job_listings.clear_image_cache()


def test_search_query_uses_title_and_a_scene_word():
    assert job_listings.image_search_query("Data Analyst", "data") == "data analyst office"
    assert job_listings.image_search_query("UI Designer", "design") == "ui designer laptop"
    assert job_listings.image_search_query("Senior Product Designer (UI/UX)", "") == "product designer laptop"


def test_company_logo_keys_skip_stock_apis(monkeypatch):
    def fail_get(*_args, **_kwargs):
        raise AssertionError("stock API should not be called when a logo is present")

    monkeypatch.setattr(job_listings.requests, "get", fail_get)
    samples = [
        {"companyLogo": "https://cdn.example.com/a.png"},
        {"company_logo": "https://cdn.example.com/b.png"},
        {"logo": "https://cdn.example.com/c.png"},
        {"image": "https://cdn.example.com/d.png"},
        {"company": {"name": "Acme", "logo": "https://cdn.example.com/e.png"}},
        {"company": {"logo": {"url": "//cdn.example.com/f.png"}}},
    ]
    expected = [
        "https://cdn.example.com/a.png",
        "https://cdn.example.com/b.png",
        "https://cdn.example.com/c.png",
        "https://cdn.example.com/d.png",
        "https://cdn.example.com/e.png",
        "https://cdn.example.com/f.png",
    ]
    for item, url in zip(samples, expected):
        job = {"title": "Data Analyst", "company": "Acme", **item}
        job_listings.attach_job_images([job])
        assert job["imageUrl"] == url
        assert job["imageCredit"] is None


def test_pexels_landscape_photo_and_credit_are_cached_per_title(monkeypatch):
    monkeypatch.setenv("PEXELS_API_KEY", "pexels-test")
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        return _Response(200, {"photos": [
            {
                "width": 800,
                "height": 1200,
                "src": {"landscape": "https://images.pexels.com/portrait.jpg"},
                "photographer": "Skip Me",
                "photographer_url": "https://www.pexels.com/@skip",
                "url": "https://www.pexels.com/photo/portrait",
            },
            {
                "width": 1200,
                "height": 800,
                "src": {
                    "landscape": "https://images.pexels.com/photos/1/landscape.jpg",
                    "large": "https://images.pexels.com/photos/1/large.jpg",
                },
                "photographer": "Ada Lovelace",
                "photographer_url": "https://www.pexels.com/@ada",
                "url": "https://www.pexels.com/photo/1",
            },
        ]})

    monkeypatch.setattr(job_listings.requests, "get", fake_get)
    jobs = [
        {"title": "Data Analyst", "category": "data"},
        {"title": "data analyst!", "category": "data"},
    ]
    job_listings.attach_job_images(jobs)

    assert len(calls) == 1
    url, kwargs = calls[0]
    assert url == "https://api.pexels.com/v1/search"
    assert kwargs["headers"]["Authorization"] == "pexels-test"
    assert kwargs["params"]["query"] == "data analyst office"
    assert kwargs["params"]["orientation"] == "landscape"
    assert kwargs["timeout"] == (2, 4)
    assert jobs[0]["imageUrl"] == "https://images.pexels.com/photos/1/landscape.jpg"
    assert jobs[1]["imageUrl"] == jobs[0]["imageUrl"]
    assert jobs[0]["imageCredit"] == {
        "name": "Ada Lovelace",
        "url": "https://www.pexels.com/@ada",
        "source": "Pexels",
        "sourceUrl": "https://www.pexels.com/photo/1",
    }

    again = {"title": "Data Analyst", "category": "data"}
    job_listings.attach_job_images([again])
    assert len(calls) == 1
    assert again["imageUrl"] == jobs[0]["imageUrl"]


def test_unsplash_is_used_when_pexels_has_no_landscape_photo(monkeypatch):
    monkeypatch.setenv("PEXELS_API_KEY", "pexels-test")
    monkeypatch.setenv("UNSPLASH_ACCESS_KEY", "unsplash-test")
    calls = []

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        if "pexels" in url:
            return _Response(200, {"photos": []})
        return _Response(200, {"results": [{
            "width": 1600,
            "height": 900,
            "urls": {"regular": "https://images.unsplash.com/photo-1?w=1080"},
            "user": {"name": "Grace Hopper", "links": {"html": "https://unsplash.com/@grace"}},
            "links": {"html": "https://unsplash.com/photos/abc"},
        }]})

    monkeypatch.setattr(job_listings.requests, "get", fake_get)
    job = {"title": "UI Designer", "category": "design"}
    job_listings.attach_job_images([job])

    assert [url for url, _ in calls] == [
        "https://api.pexels.com/v1/search",
        "https://api.unsplash.com/search/photos",
    ]
    assert calls[1][1]["headers"]["Authorization"] == "Client-ID unsplash-test"
    assert calls[1][1]["params"]["query"] == "ui designer laptop"
    assert job["imageUrl"] == "https://images.unsplash.com/photo-1?w=1080"
    assert job["imageCredit"]["name"] == "Grace Hopper"
    assert job["imageCredit"]["source"] == "Unsplash"
    assert job["imageCredit"]["url"] == "https://unsplash.com/@grace?utm_source=boi_academy&utm_medium=referral"
    assert job["imageCredit"]["sourceUrl"].startswith("https://unsplash.com/photos/abc?")


def test_missing_keys_and_provider_errors_leave_image_url_null(monkeypatch):
    calls = {"n": 0}

    def counting_get(*_args, **_kwargs):
        calls["n"] += 1
        raise requests.Timeout("slow")

    monkeypatch.setattr(job_listings.requests, "get", counting_get)
    bare = {"title": "Data Analyst", "company": "Acme"}
    job_listings.attach_job_images([bare])
    assert calls["n"] == 0
    assert bare["imageUrl"] is None
    assert bare["imageCredit"] is None

    monkeypatch.setenv("PEXELS_API_KEY", "pexels-test")
    job = {"title": "Backend Developer", "company": "Acme", "description": "Keep me"}
    job_listings.attach_job_images([job])
    assert job["title"] == "Backend Developer"
    assert job["description"] == "Keep me"
    assert job["imageUrl"] is None
    assert job["imageCredit"] is None
    failed_calls = calls["n"]
    assert failed_calls == 1
    job_listings.attach_job_images([{"title": "Backend Developer"}])
    assert calls["n"] == failed_calls


def test_feed_keeps_newest_jobs_with_stable_ids():
    first = job_listings.assemble_jobs([], [
        {
            "title": "Ancient Role",
            "company": "Old Co",
            "posted_date": "2020-01-01",
            "url": "https://example.com/old",
        },
        {
            "title": "Mid Role",
            "company": "Mid Co",
            "posted_date": "2026-11-01",
            "platformId": "board-mid",
            "url": "https://example.com/mid",
        },
    ], [], now=NOW, limit=20)
    assert first[0]["id"] == "apify:board-mid"
    assert first[0]["postedAt"] == "2026-11-01T00:00:00Z"

    refreshed = job_listings.assemble_jobs([], [
        {
            "title": "Brand New",
            "company": "New Co",
            "postedDate": "1 day ago",
            "url": "https://example.com/new",
        },
        {
            "title": "Mid Role",
            "company": "Mid Co",
            "platformId": "board-mid",
            "url": "https://example.com/mid",
        },
    ], first, now=NOW, limit=20)
    titles = [job["title"] for job in refreshed]
    assert titles == ["Brand New", "Mid Role"]
    assert "Ancient Role" not in titles
    mid = refreshed[1]
    assert mid["id"] == "apify:board-mid"
    assert mid["postedAt"] == "2026-11-01T00:00:00Z"
    assert refreshed[0]["postedAt"] == "2026-12-03T12:00:00Z"

    again = job_listings.assemble_jobs([], [
        {
            "title": "Mid Role",
            "company": "Mid Co",
            "platformId": "board-mid",
            "url": "https://example.com/mid",
        },
    ], [], now=NOW)
    assert again[0]["id"] == mid["id"]


def test_batch_is_capped_and_sorted_newest_first(monkeypatch):
    monkeypatch.setenv("JOBS_MAX", "2")
    monkeypatch.setenv("JOBS_REFRESH_HOURS", "6")
    assert job_listings.jobs_max() == 2
    assert job_listings.jobs_refresh_seconds() == 6 * 60 * 60

    items = [
        {
            "title": "Role %s" % day,
            "company": "Co",
            "posted_date": "2026-12-%02d" % day,
            "url": "https://example.com/%s" % day,
        }
        for day in range(1, 6)
    ]
    jobs = job_listings.assemble_jobs(
        [{"title": "New AI Role", "company": "Bot", "applyUrl": "https://ai.example/1"}],
        items,
        [],
        now=NOW,
        limit=job_listings.jobs_max(),
    )
    assert [job["title"] for job in jobs] == ["Role 5", "New AI Role"]
    assert jobs[0]["postedAt"] == "2026-12-05T00:00:00Z"
    assert jobs[1]["id"].startswith("ai:")
    assert jobs[1]["postedAt"] == "2026-12-04T12:00:00Z"


def test_public_job_shape_uses_apify_logo_and_normalized_fields():
    raw = {
        "title": "Data Analyst",
        "company_name": "Example Analytics",
        "location": {"raw": "Remote, United States"},
        "job_type": "Full-time",
        "salary_minimum": 85000,
        "salary_maximum": 105000,
        "salary_currency": "USD",
        "description": "Turn operational data into reports.",
        "skills": ["SQL", "Excel"],
        "experience_range": "Entry level",
        "job_function": "Data Analysis",
        "official_url": "https://careers.example.com/jobs/data-analyst",
        "posted_date": "2026-12-01",
        "company_logo": "https://cdn.example.com/logo.png",
    }
    job = job_listings.assemble_jobs([], [raw], [], now=NOW)[0]
    assert job == {
        "id": job["id"],
        "title": "Data Analyst",
        "company": "Example Analytics",
        "location": "Remote, United States",
        "type": "Full-time",
        "price": "USD 85000-105000",
        "description": "Turn operational data into reports.",
        "responsibilities": "",
        "requiredSkills": ["SQL", "Excel"],
        "experienceLevel": "Entry level",
        "category": "Data Analysis",
        "applyUrl": "https://careers.example.com/jobs/data-analyst",
        "url": "https://careers.example.com/jobs/data-analyst",
        "postedAt": "2026-12-01T00:00:00Z",
        "imageUrl": "https://cdn.example.com/logo.png",
        "imageCredit": None,
    }
    assert job["id"].startswith("apify:")
    assert len(job["id"].split(":", 1)[1]) == 16


def test_ai_ids_ignore_a_fresh_model_id():
    item = {
        "id": "random-1",
        "title": "UI Designer",
        "company": "Studio",
        "applyUrl": "https://studio.example/apply",
    }
    first = job_listings.assemble_jobs([item], [], [], now=NOW)[0]
    item["id"] = "random-2"
    second = job_listings.assemble_jobs([item], [], [], now=NOW)[0]
    assert first["id"] == second["id"]
    assert first["id"].startswith("ai:")


def test_defaults_for_invalid_limits(monkeypatch):
    monkeypatch.setenv("JOBS_MAX", "0")
    monkeypatch.setenv("JOBS_REFRESH_HOURS", "nope")
    assert job_listings.jobs_max() == 20
    assert job_listings.jobs_refresh_seconds() == 12 * 60 * 60


def test_jobs_endpoint_keeps_logo_and_survives_a_photo_timeout(monkeypatch):
    import api_server

    api_server._jobs_cache.update(jobs=[], expires_at=0.0)
    monkeypatch.setenv("NVIDIA_API_KEY", "nv-test")
    monkeypatch.setenv("APIFY_TOKEN", "apify-test")
    monkeypatch.setenv("PEXELS_API_KEY", "pexels-test")

    def fake_post(url, **_kwargs):
        if "nvidia" in url:
            body = [{
                "title": "UI Designer",
                "company": "Studio",
                "location": "Remote",
                "type": "Contract",
                "price": "$40/hr",
                "description": "Design interfaces.",
                "responsibilities": "Ship screens.",
                "requiredSkills": ["Figma"],
                "experienceLevel": "Junior",
                "category": "design",
                "applyUrl": "https://studio.example/apply",
            }]
            return _Response(200, {"choices": [{"message": {"content": json.dumps(body)}}]})
        return _Response(200, [{
            "title": "Data Analyst",
            "companyName": "Example Analytics",
            "location": "Austin, TX",
            "jobType": "fulltime",
            "description": "Reports.",
            "companyLogo": "https://cdn.example.com/logo.png",
            "postedDate": "2 days ago",
            "applyUrl": "https://example.com/jobs/1",
            "skills": ["SQL"],
        }])

    def fake_get(*_args, **_kwargs):
        raise requests.Timeout("slow")

    monkeypatch.setattr(api_server.requests, "post", fake_post)
    monkeypatch.setattr(job_listings.requests, "get", fake_get)
    response = api_server.app.test_client().get("/api/jobs")
    assert response.status_code == 200
    payload = response.get_json()
    by_title = {job["title"]: job for job in payload["jobs"]}
    assert by_title["Data Analyst"]["imageUrl"] == "https://cdn.example.com/logo.png"
    assert by_title["Data Analyst"]["imageCredit"] is None
    assert by_title["Data Analyst"]["requiredSkills"] == ["SQL"]
    assert by_title["UI Designer"]["imageUrl"] is None
    assert by_title["UI Designer"]["imageCredit"] is None
    assert by_title["UI Designer"]["price"] == "$40/hr"
    cached = api_server.app.test_client().get("/api/jobs")
    assert cached.status_code == 200
    assert cached.get_json()["cached"] is True
    api_server._jobs_cache.update(jobs=[], expires_at=0.0)

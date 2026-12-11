"""0.3.1: redirects are never followed.

A WAF in front of Grist (Imperva/Incapsula on grist.numerique.gouv.fr) answers
a request without its cookies with a 302 to the same URL. `requests` would
follow it as a GET and drop the body, so a PUT would look like a success.
"""

import asyncio

import pytest
from conftest import DOC, KEY, SNAP, UPS
from snakemake_interface_common.exceptions import WorkflowError
from test_plugin import Cache, obj, push

import snakemake_storage_plugin_grist as plugin
from snakemake_storage_plugin_grist.client import GristClient, GristError

ROWS = [{"ordre": 3, "competence": "c", "activite": "z"}]


def test_put_bounced_by_waf_is_resent_as_put(make_provider, fake):
    provider = make_provider()
    obj(provider, UPS).exists()
    fake.seen.clear()
    fake.waf_bounces, fake.waf_method = 1, "PUT"
    push(provider, ROWS)
    first, second = [s for s in fake.seen if s["method"] == "PUT"]
    assert first["method"] == second["method"] == "PUT"
    assert first["path"] == second["path"] and first["body"] == second["body"]
    assert first["cookie"] == "" and second["cookie"].startswith("incap_ses_1=")
    assert len(fake.puts) == 1
    assert fake.tables[(DOC, "Revue")].find(ordre=3)[0]["fields"]["competence"] == "c"
    assert obj(make_provider(), UPS).exists()


def test_put_bounced_twice_over_http_keeps_method_body_and_cookies(make_provider, fake):
    """With a real `requests.Session` against a local server."""
    url, stop = fake.serve()
    try:
        provider = make_provider()
        provider.client = GristClient(url, KEY, sleep=lambda s: None)
        obj(provider, UPS).exists()
        fake.seen.clear()
        fake.waf_bounces, fake.waf_method = 2, "PUT"
        push(provider, ROWS)
    finally:
        stop()
    # The push reads the table around its PUT: the same PUT, three times, each after the last cookie.
    sent = [s for s in fake.seen if s["method"] != "GET"]
    assert [s["method"] for s in sent] == ["PUT"] * 3
    assert all(s["body"] == sent[0]["body"] and s["path"] == sent[0]["path"] for s in sent)
    assert "incap_ses_1" not in sent[0]["cookie"]
    first_cookie = f"incap_ses_1={fake.seen.index(sent[0]) + 1}"
    assert sent[1]["cookie"] == first_cookie
    assert sent[2]["cookie"] == f"incap_ses_1={fake.seen.index(sent[1]) + 1}"
    assert len(fake.puts) == 1
    assert fake.tables[(DOC, "Revue")].find(ordre=3)


def test_redirect_to_another_host_raises(make_provider, fake):
    fake.waf_bounces = 1
    fake.waf_location = "https://elsewhere.example/api/docs/Doc1/tables/Revue/records"
    with pytest.raises(WorkflowError, match="another host") as e:
        obj(make_provider(), SNAP).exists()
    assert len(fake.seen) == 1
    assert "elsewhere.example" in str(e.value) and KEY not in str(e.value)


def test_put_redirected_to_another_host_raises_over_http(make_provider, fake):
    url, stop = fake.serve()
    try:
        provider = make_provider()
        provider.client = GristClient(url, KEY, sleep=lambda s: None)
        obj(provider, UPS).exists()
        fake.seen.clear()
        fake.waf_bounces, fake.waf_method = 1, "PUT"
        fake.waf_location = "http://elsewhere.invalid/x"
        with pytest.raises(WorkflowError, match="another host"):
            push(provider, ROWS)
    finally:
        stop()
    assert [s["method"] for s in fake.seen if s["method"] != "GET"] == ["PUT"]
    assert fake.puts == []


def test_endless_redirects_raise_after_retries(fake):
    sleeps = []
    client = GristClient("https://grist.example", KEY, session=fake.session(), sleep=sleeps.append)
    fake.waf_bounces = 100
    with pytest.raises(GristError) as e:
        client.put_records(DOC, "Revue", [{"require": {"ordre": 1}, "fields": {"competence": "z"}}])
    message = str(e.value)
    assert "PUT" in message and "/api/docs/Doc1/tables/Revue/records" in message and "302" in message
    assert KEY not in message
    assert [s["method"] for s in fake.seen] == ["PUT"] * (client.retries + 1)
    assert sleeps == [0.5 * 2**i for i in range(client.retries)]
    assert fake.puts == []


def test_planning_through_waf_is_get_only(make_provider, fake):
    push(make_provider(), ROWS)
    fake.get_only = True
    fake.log.clear()
    fake.seen.clear()
    provider = make_provider()
    for query in (SNAP, UPS):
        fake.waf_bounces = 2
        o = obj(provider, query)
        assert o.exists()
        o.mtime()
        asyncio.run(o.inventory(Cache()))
        fake.waf_bounces = 1
        assert plugin.drift(query, provider.settings, local_prefix=None, session=fake.session()) == "ok"
    assert {s["method"] for s in fake.seen} == {"GET"}
    assert set(fake.methods()) == {"GET"}

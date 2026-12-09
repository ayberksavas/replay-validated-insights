from timemachine.ingest_github import GitHub, restart_since


class Fake(GitHub):
    """A listing sorted by updated_at that, like GitHub, errors on page 100 and honours `since`."""
    def __init__(self, n):
        self.gh, self.token, self.requests, self.capped = None, None, 0, []
        self.rows = [{"id": i, "updated_at": f"2020-01-01T00:{i // 3600:02d}:{i % 3600 // 60:02d}:{i % 60:02d}Z"} for i in range(n)]

    def page(self, endpoint, n):
        assert n < 100, "page 100 must never be requested"
        rows = self.rows
        if "since=" in endpoint:
            since = endpoint.split("since=")[1].split("&")[0]
            rows = [r for r in rows if r["updated_at"] >= since]
        return rows[(n - 1) * 100: n * 100]


def test_listing_beyond_the_page_cap_resumes_from_last_updated_at():
    g = Fake(12000)
    ids = {r["id"] for items in g.pages("x/issues?per_page=100&sort=updated&direction=asc", resume=restart_since) for r in items}
    assert ids == set(range(12000)) and not g.capped


def test_listing_without_resume_stops_and_reports_the_cap():
    g = Fake(12000)
    n = sum(len(i) for i in g.pages("x/issues/events?per_page=100"))
    assert n == 9900 and g.capped == ["x/issues/events"]

# Workday detail request backoff

If a posting-detail request returns HTTP 429, skip remaining detail requests on that board during that pass. Keep the results already observed, including usable locations from the listing response. Mark that scan incomplete so missing details cannot be taken as closure evidence. Initial search failures still use the existing shared retry rules. This reduces pressure and preserves verified results; it does not restore boards that already throttle the initial search.

After publication, compare Workday accepted counts and throttled requests with a similar previous run. Keep the existing freshness cutoff. Restoring unavailable boards requires supported provider access or verified alternative sources.

# GP-01 decision record

Source excerpts from the gateway planning discussion, 2026-12-31. Only the task decisions are reproduced. Baseline [RC-13](https://github.com/pvd232/vp/tree/RC-13) supplies the existing CLI and gateway rules. Review the source inventory before updating the links.

- Gateway scope — “let's start with read-only planning on the gateway.”
- Ownership — “we need this to be a core capability of the gateway. modularly designed as an on demand service”
- Qualification in the next turn — “not necessarily on demand. i just said that but didn't really think it through”
- Production independence — “my mac shouldn't even be in the picture for prod”
- Data completeness — “full capacity coverage”
- Timing — “live cold and warm CPU and GPU benchmarks” and “under 5 seconds.”
- Price reuse — “cache these” referred to the current prices fetched for previews.
- Review — “same git policy, max subagent review” and “I want to write this pairblock. Please output the proposed code here after review.”
- Delivery — “I want each pairblock tagged to a git commit that captures the entire implementation, for my review.”
- Working directory — “stop working out of my damn Documents directory”
- Administration — “DONT notify me until the end of the task” concerned IAM reporting. Organization policy changes still require advance notice.

The endorsed gateway direction listed “Authenticated Google Cloud connections”, “Regional pricing and machine inventory caches”, “Fresh capacity forecasts for frequently requested hardware”, “Regional runtime manifest caches” and “Placement and ranking logic”. The later instruction selects the read-only planning slice first. Runtime manifest access must be accounted for before claiming project planning. No decision requires continuous polling, SQLite, a particular socket, a Mac fallback or a specific GC policy.

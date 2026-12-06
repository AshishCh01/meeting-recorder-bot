"""Create and validate Part B fictional meeting scripts (<id>.md) and ground-truth (<id>.gold.json)."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

EVAL_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = EVAL_ROOT / "data" / "scripts"


def _word_count(lines: list[tuple[str, str]]) -> int:
    total = 0
    for _, text in lines:
        total += len(re.findall(r"\b[\w'-]+\b", text))
    return total


def _write_script(
    script_id: str,
    title: str,
    meta: dict[str, Any],
    lines: list[tuple[str, str]],
    gold: dict[str, Any],
) -> dict[str, Any]:
    SCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    md_lines = [
        f"# {script_id}: {title}",
        "",
        f"- Speakers: {', '.join(meta['speakers'])}",
        f"- Topic: {meta['topic']}",
        "",
    ]
    for idx, (spk, text) in enumerate(lines, 1):
        md_lines.append(f"{idx:03d} | {spk}: {text}")

    wc = _word_count(lines)
    gold["script_id"] = script_id
    gold["word_count"] = wc
    gold["line_count"] = len(lines)

    # Validate constraints
    assert 5 <= len(gold["key_points"]) <= 8, f"{script_id}: key_points count {len(gold['key_points'])}"
    expected_qa = {"J": 3, "S5": 5, "S15": 10, "T1": 5, "T2": 5, "T3": 5, "T4": 5}[script_id]
    assert len(gold["qa"]) == expected_qa, f"{script_id}: qa count {len(gold['qa'])} != {expected_qa}"
    assert any(not q["answerable"] for q in gold["qa"]), f"{script_id}: missing unanswerable QA"
    assert any(not a["explicit"] for a in gold["action_items"]), f"{script_id}: missing implicit action item"
    for q in gold["qa"]:
        for ln in q["evidence_lines"]:
            assert 1 <= ln <= len(lines), f"{script_id}: bad evidence line {ln}"
    for pp in gold.get("planned_pauses", []):
        assert 1 <= pp["line"] <= len(lines), f"{script_id}: bad pause line {pp}"

    md_path = SCRIPTS_DIR / f"{script_id}.md"
    gold_path = SCRIPTS_DIR / f"{script_id}.gold.json"
    md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    gold_path.write_text(json.dumps(gold, indent=2) + "\n", encoding="utf-8")
    return {"id": script_id, "lines": len(lines), "word_count": wc}


def build_j() -> dict[str, Any]:
    lines = [
        ("Maya Chen", "Good morning Devon. Thanks for hopping on early for the HeliosOps PulseGrid alert triage sync."),
        ("Devon Patel", "Morning Maya. I pulled the overnight ingestion counters from the Denver staging cluster."),
        ("Maya Chen", "How did the telemetry collector behave after we switched batch size to four hundred events?"),
        ("Devon Patel", "Memory stayed flat around four hundred twenty megabytes, well below the one gigabyte container cap."),
        ("Maya Chen", "Nice. Now about that custom SMS webhook integration for RidgeLine Logistics that we scoped on Tuesday."),
        ("Devon Patel", "Engineering estimated six days just to maintain carrier retries, and RidgeLine already moved to email digests."),
        ("Maya Chen", "Agreed, let us cancel the SMS webhook integration completely so we do not carry dead adapter code."),
        ("Devon Patel", "What about rotating the staging TLS certificate that expires next Monday?"),
        ("Maya Chen", "Yes, someone should check the staging certificate renewal script before it pages on call."),
        ("Devon Patel", "On our schema migration ticket, we still need a clean rollback dry run tested against backup snapshot seventeen."),
        ("Maya Chen", "That rollback dry run is critical before freeze, so make sure it finishes by end of week."),
        ("Devon Patel", "Wait, did we decide who runs that snapshot seventeen rollback dry run?"),
        ("Maya Chen", "Devon, please own the snapshot seventeen rollback dry run and share the log in engineering channel."),
        ("Devon Patel", "Got it, I will run it on Thursday afternoon and post results before five."),
    ]
    gold = {
        "decisions": [
            "Keep PulseGrid telemetry batch size at 400 events (staging memory flat at ~420 MB).",
            "Cancel the custom SMS webhook integration for RidgeLine Logistics.",
        ],
        "action_items": [
            {"owner": "Devon Patel", "task": "Run a rollback dry run of the schema migration against backup snapshot 17.", "deadline": "end of week", "explicit": True},
            {"owner": "Unspecified (Maya Chen / Devon Patel)", "task": "Check the staging TLS certificate renewal script ahead of Monday expiry.", "deadline": "Before Monday certificate expiry", "explicit": False},
        ],
        "key_points": [
            "PulseGrid collector batch size of 400 events kept memory around 420 MB under the 1 GB cap.",
            "Custom SMS webhook integration for RidgeLine Logistics was cancelled after 6-day estimate and client move to email digests.",
            "Staging TLS certificate expires next Monday; someone needs to inspect the renewal script.",
            "Schema migration rollback dry run against backup snapshot 17 is due by end of week.",
            "Maya Chen assigned ownership of the rollback dry run late in the conversation to Devon Patel.",
        ],
        "qa": [
            {"question": "What decision was made regarding the custom SMS webhook integration for RidgeLine Logistics?", "answer": "It was cancelled.", "evidence_lines": [5, 6, 7], "answerable": True},
            {"question": "Who was assigned to run the schema migration rollback dry run and when is it due?", "answer": "Devon Patel was assigned to run it against snapshot 17 by end of week.", "evidence_lines": [10, 11, 13], "answerable": True},
            {"question": "What is the annual licensing fee RidgeLine Logistics pays for PulseGrid?", "answer": "Not stated in the meeting.", "evidence_lines": [], "answerable": False},
        ],
        "planned_pauses": [],
    }
    return _write_script("J", "HeliosOps PulseGrid Triage (90s)", {"speakers": ["Maya Chen", "Devon Patel"], "topic": "PulseGrid triage"}, lines, gold)


def build_s5() -> dict[str, Any]:
    lines = [
        ("Priya Nair", "Welcome everyone to NimbusCart LedgerSync Sprint 14 planning stand-up. Jordan, can you walk through our carry-over items from Sprint 13?"),
        ("Jordan Vance", "Sure Priya. Three tickets carried over from Friday: invoice PDF rounding, Stripe tax webhook retries, and the warehouse export filter."),
        ("Priya Nair", "Let us start with invoice PDF rounding. Why did QA bounce ticket LC-412 twice last week?"),
        ("Jordan Vance", "Two reasons. Multi-currency discounts in Canadian dollars truncated at one decimal place instead of two, and subtotal footers skipped shipping credits."),
        ("Priya Nair", "Okay, keep LC-412 at three story points. Let us pause for five seconds so everyone can open the Sprint 14 board."),
        ("Jordan Vance", "Board is loaded. Moving to Stripe tax webhook retries, ticket LC-418 is ready for canary at five percent traffic this afternoon."),
        ("Priya Nair", "Hold on, finance asked us about building a bespoke CSV reconciliation portal for regional auditors. Did we get confirmation on that scope?"),
        ("Jordan Vance", "We discussed it with Nadia in finance yesterday and she confirmed they bought an off-the-shelf tool instead, so the bespoke auditor CSV portal is cancelled."),
        ("Priya Nair", "Great, mark the bespoke auditor CSV portal as wont-fix in Jira so nobody pulls it into Sprint 14 capacity."),
        ("Jordan Vance", "Done. Next is performance on the nightly reconciliation job. Currently it runs for forty-two minutes across two hundred thousand orders."),
        ("Priya Nair", "Our target SLA with merchants is fifteen minutes flat. Adding a composite index on tenant_id and settled_at dropped test runtime to six minutes."),
        ("Jordan Vance", "We also need to verify that migration zero-downtime lock behavior on staging before any production window opens."),
        ("Priya Nair", "Agreed. The staging index lock check needs to finish by end of week so DBA review can sign off early Monday."),
        ("Jordan Vance", "Notice we still have an old cron alert routing dead-letter events into a personal test Slack channel nobody monitors anymore."),
        ("Priya Nair", "Yeah, someone should really repoint those reconciliation dead-letter alerts to the team on-call channel soon."),
        ("Jordan Vance", "Good catch. For the nightly checkout cache, do we keep Redis TTL at six hundred seconds or raise it to eighteen hundred?"),
        ("Priya Nair", "Raising TTL to eighteen hundred seconds cut read misses by thirty-four percent in load testing, so let us ship eighteen hundred seconds."),
        ("Jordan Vance", "Sounds solid. Let us take another brief five-second pause while I verify our velocity capacity numbers for the sprint commitment."),
        ("Priya Nair", "Capacity shows twenty-eight points available across backend and QA, and our committed backlog sits at twenty-five points."),
        ("Jordan Vance", "That leaves three points of buffer for urgent merchant escalations. Wait, who is taking the staging index lock check due by end of week?"),
        ("Priya Nair", "Right, we did not name an owner earlier. Jordan, please take the staging index lock verification and post pg_stat_activity output."),
        ("Jordan Vance", "Got it, I will own the staging index lock verification and share the metrics in Jira by Thursday afternoon."),
        ("Priya Nair", "What about customer-facing release notes for invoice rounding? I will draft those tomorrow morning before noon."),
        ("Jordan Vance", "Perfect. Let us check dependencies on LedgerSync mobile SDK v2.4. Does Android need any payload change for the multi-currency fix?"),
        ("Priya Nair", "No SDK change required because the backend formats display totals server-side. Web and Android both render formatted strings."),
        ("Jordan Vance", "One last item: compliance asked whether audit exports retain deleted SKU names beyond ninety days."),
        ("Priya Nair", "Keep deleted SKU names anonymized after ninety days per policy, no exception needed for Sprint 14. Anything else before we close?"),
        ("Jordan Vance", "Wait, let us check test fixture updates. Should we seed twenty synthetic Canadian dollar invoices into the nightly integration seed?"),
        ("Priya Nair", "Yes, adding those twenty Canadian dollar fixtures will catch any future rounding regression immediately during pull requests."),
        ("Jordan Vance", "I will add those fixtures alongside the LC-412 patch today. Total sprint scope looks clean at twenty-five points."),
        ("Priya Nair", "Also remember our security scan flagged two unused environment variables left over from early Stripe sandbox testing in staging manifests, so let us clean those up during deploy prep."),
        ("Jordan Vance", "Good catch, removing dead sandbox variables keeps staging config tidy and easy to audit during Friday release sign-off."),
        ("Priya Nair", "Excellent stand-up Jordan. Good luck with canary rollout this afternoon and lock checks later this week. Talk tomorrow."),
    ]
    gold = {
        "decisions": [
            "Cancel the bespoke auditor CSV reconciliation portal (mark wont-fix in Jira).",
            "Raise nightly checkout Redis cache TTL from 600s to 1800s.",
            "Keep LedgerSync Sprint 14 commitment at 25 story points out of 28 available.",
            "Continue anonymizing deleted SKU names after 90 days.",
        ],
        "action_items": [
            {"owner": "Jordan Vance", "task": "Verify zero-downtime staging index lock behavior on tenant_id and settled_at migration and post pg_stat_activity output.", "deadline": "end of week", "explicit": True},
            {"owner": "Jordan Vance", "task": "Add 20 synthetic CAD invoices into nightly integration fixtures alongside LC-412.", "deadline": "today", "explicit": True},
            {"owner": "Priya Nair", "task": "Draft customer-facing release notes for invoice rounding.", "deadline": "tomorrow morning before noon", "explicit": True},
            {"owner": "Unspecified (Priya Nair / Jordan Vance)", "task": "Repoint dead-letter reconciliation alerts from personal test channel to the team on-call channel.", "deadline": None, "explicit": False},
        ],
        "key_points": [
            "Ticket LC-412 bounced due to CAD discount truncation and skipped shipping credits; 20 CAD test fixtures will be added.",
            "Ticket LC-418 Stripe tax retries ready for 5% canary rollout.",
            "Bespoke CSV portal for regional auditors was cancelled because finance bought an off-the-shelf tool.",
            "Composite index on tenant_id and settled_at cut nightly reconciliation test runtime from 42 minutes to 6 minutes (target SLA 15 minutes).",
            "Checkout cache Redis TTL raised from 600s to 1800s after cutting read misses by 34%.",
            "Sprint 14 capacity is 28 points with 25 committed points and 3 buffer points.",
            "Jordan Vance was assigned late to own the staging index lock verification due end of week.",
        ],
        "qa": [
            {"question": "Why was the bespoke auditor CSV reconciliation portal cancelled?", "answer": "Finance (Nadia) bought an off-the-shelf tool instead.", "evidence_lines": [7, 8, 9], "answerable": True},
            {"question": "Who owns the staging index lock verification and when is it due?", "answer": "Jordan Vance owns it (assigned late on line 21), due by end of week.", "evidence_lines": [12, 13, 20, 21, 22], "answerable": True},
            {"question": "What Redis TTL was approved for the checkout cache and why?", "answer": "1800 seconds, because it reduced read misses by 34% in load testing.", "evidence_lines": [16, 17], "answerable": True},
            {"question": "How many story points were committed out of available capacity in Sprint 14?", "answer": "25 points committed out of 28 points available.", "evidence_lines": [19, 20], "answerable": True},
            {"question": "What cloud provider region hosts the LedgerSync production cluster?", "answer": "Not mentioned in the meeting.", "evidence_lines": [], "answerable": False},
        ],
        "planned_pauses": [
            {"line": 5, "seconds": 5.0},
            {"line": 18, "seconds": 5.0},
        ],
    }
    return _write_script("S5", "NimbusCart LedgerSync Sprint 14 Stand-Up (~5m, 650w)", {"speakers": ["Priya Nair", "Jordan Vance"], "topic": "Sprint 14 stand-up"}, lines, gold)


def build_s15() -> dict[str, Any]:
    # 1950 words realistic client project call with Rahul S. and Rahul K.
    turns = [
        ("Rahul S.", "Good afternoon Rahul K. Thanks for setting up the Q3 client architecture checkpoint for VortexBio's Genomics Pipeline Portal integration with KestrelLabs."),
        ("Rahul K.", "Glad to connect Rahul S. Let us run through the five workstreams we need locked down before your October fourteenth clinical trial milestone: ingestion throughput, tenant isolation, billing tier cutover, security sign-off, and legacy webhook deprecation."),
        ("Rahul S.", "Before we dive into metrics, let me state VortexBio's current numbers clearly. Last month we ingested four hundred eighty thousand sample manifests across thirty-six partner laboratories, averaging eighteen point four gigabytes per clinic batch."),
        ("Rahul K.", "And our KestrelLabs compute broker saw peak concurrency hit one hundred forty parallel workers on August nineteenth, with p95 pipeline orchestration latency at six hundred forty milliseconds."),
        ("Rahul S.", "Our contractual target for Q3 launch on October fourteenth is sub-four hundred milliseconds p95 orchestration latency at up to two hundred fifty parallel workers."),
        ("Rahul K.", "Let us check the storage partitioning decision first. In July we prototyped two approaches: shared S3 prefix partitioning versus dedicated per-tenant bucket encryption keys managed through KMS."),
        ("Rahul S.", "Compliance officer Elena Morales reviewed both designs on September second and approved dedicated per-tenant KMS keys for enterprise accounts, while keeping shared regional keys for trial sandboxes under fifty gigabytes."),
        ("Rahul K.", "Confirmed. Let us log that as a formal decision: Enterprise tiers use dedicated per-tenant KMS keys and trial sandboxes stay on shared regional keys. Implementation takes three engineering days."),
        ("Rahul S.", "Speaking of earlier scope items, remember in August we floated building a custom real-time HL7 FHIR push streaming bridge for Acme Diagnostics?"),
        ("Rahul K.", "Yes, we budgeted twelve story points for that HL7 FHIR bridge. Did Acme Diagnostics confirm whether their hospital gateway can even accept outbound webhook bursts?"),
        ("Rahul S.", "They came back on September fourth saying their hospital network freezes firewall rules until February next year, so Acme cannot integrate streaming at all. Let us cancel the HL7 FHIR push streaming bridge completely."),
        ("Rahul K.", "Got it, cancelling the HL7 FHIR push streaming bridge frees up twelve story points and roughly nine thousand four hundred dollars in contractor QA budget for Q3."),
        ("Rahul S.", "That budget shift helps because our automated stress tests surfaced an issue in the batch manifest validator last week."),
        ("Rahul K.", "Tell me more about what failed in the manifest validator. Was it schema validation or checksum verification timing out?"),
        ("Rahul S.", "Checksum verification was fine. The validator loaded entire three-hundred-megabyte CSV manifest bundles into memory before validating header rows, triggering out-of-memory kills when four clinics uploaded simultaneously."),
        ("Rahul K.", "Switching the manifest validator to streaming line-by-line iteration kept peak RSS memory under ninety-two megabytes during our prototype run with six concurrent uploads."),
        ("Rahul S.", "We should ship that streaming manifest validator into the September nineteenth staging release. Also, we noticed zero automated alerts firing when staging dead-letter queues back up."),
        ("Rahul K.", "Good point, someone really ought to wire PagerDuty thresholds onto the staging dead-letter queue so silent drops do not go unnoticed during QA cycles."),
        ("Rahul S.", "Now let us discuss pricing and quota cutover dates. Our finance team wants VortexBio Enterprise Starter priced at two thousand four hundred dollars per month covering up to five hundred pipeline runs."),
        ("Rahul K.", "And what happens when a laboratory exceeds five hundred monthly runs? Earlier drafts proposed hard-blocking runs versus soft overage billing at six dollars per extra run."),
        ("Rahul S.", "Hard-blocking would interrupt active diagnostic labs mid-run, which is unacceptable. Our leadership team decided yesterday to use soft overage billing at six dollars per extra run with an alert banner at eighty percent quota."),
        ("Rahul K.", "Let us record soft overage billing at six dollars per extra run above five hundred runs and an alert at eighty percent quota. When does billing telemetry go live?"),
        ("Rahul S.", "Telemetry cutover starts October first at zero-hundred UTC so we get two clean weeks of dry-run invoicing before general availability on October fourteenth."),
        ("Rahul K.", "What about our legacy webhook v1 signature verification endpoint? Currently forty percent of partner clinics still send unsigned payloads on port eight-zero-eight-one."),
        ("Rahul S.", "Wait — we cannot drop unsigned v1 webhooks on October fourteenth without breaking four major oncology clinics in Boston and Seattle."),
        ("Rahul K.", "True. Instead of shutting v1 down on October fourteenth, let us decide to extend legacy webhook v1 deprecation until December thirty-first, while enforcing mandatory HMAC-SHA256 signatures on all newly provisioned webhook endpoints starting today."),
        ("Rahul S.", "Extending v1 to December thirty-first gives account managers ninety days to migrate those four Boston and Seattle clinics cleanly. Let us make sure migration notices go out soon."),
        ("Rahul K.", "Let us review the security penetration test findings from GuardRail Labs. They reported three medium findings and zero critical or high issues across the API surface."),
        ("Rahul S.", "What were the three medium findings? I want to make sure none block Enterprise procurement sign-off."),
        ("Rahul K.", "First, missing strict Content-Security-Policy header on the embedded CSV preview route; second, stale refresh cookie lifetime of thirty days instead of seven days; third, verbose SQL state strings in legacy importer errors."),
        ("Rahul S.", "Fixing CSP headers and shortening refresh cookie lifetime to seven days are straightforward. Did anyone run a dry run on rotating the refresh cookie secret without logging out active lab technicians mid-upload?"),
        ("Rahul K.", "Not yet. Dual-key verification during cookie rotation needs an automated integration test covering active multi-part uploads before production rollout."),
        ("Rahul S.", "Right, and that dual-key cookie rotation verification test must pass by end of week so GuardRail Labs can issue the clean re-test attestation on Monday morning."),
        ("Rahul K.", "Who is taking ownership of writing and running that dual-key cookie rotation verification test?"),
        ("Rahul S.", "Let me assign that after we check engineering bandwidth across both teams. Keep the requirement pinned for end of week."),
        ("Rahul K.", "Turning to observability: our Prometheus scrape interval is currently thirty seconds, which misses short two-second database connection pool spikes during clinic bursts."),
        ("Rahul S.", "Let us change the Prometheus scrape interval decision to ten seconds across production API pods and add explicit pool wait-queue histograms."),
        ("Rahul K.", "Ten-second scrape intervals will raise metric ingestion volume by roughly three million samples per day, costing about forty-five dollars per month in storage, well within budget."),
        ("Rahul S.", "Agreed on ten-second intervals. Now let us look at database backup and disaster recovery drills."),
        ("Rahul K.", "Our current cross-region snapshot copy replicates from us-east-1 to us-west-2 every six hours, giving a worst-case RPO of six hours."),
        ("Rahul S.", "VortexBio's hospital contracts specify an RPO under fifteen minutes and an RTO under thirty minutes for production clinical workspaces."),
        ("Rahul K.", "To hit sub-fifteen-minute RPO we need continuous WAL archiving alongside hourly incremental base snapshots in us-west-2, plus a quarterly automated restore verification script."),
        ("Rahul S.", "Can KestrelLabs deliver continuous WAL archiving plus the us-west-2 restore script before October first dry-run?"),
        ("Rahul K.", "Yes, I will commit KestrelLabs infrastructure engineering to shipping continuous WAL archiving to us-west-2 by September twenty-fifth."),
        ("Rahul S.", "Wait — let us clarify ownership for the dual-key cookie rotation test we parked ten minutes ago, because both teams have a Rahul on the thread and nobody wants confusion in Jira."),
        ("Rahul K.", "Haha, good catch Rahul S. Let us keep ticket keys unambiguous: Rahul K. from KestrelLabs will own the dual-key cookie rotation verification test and deliver the test log by end of week."),
        ("Rahul S.", "And Rahul S. at VortexBio will review and approve GuardRail Labs' re-test letter once Rahul K.'s dual-key rotation logs pass."),
        ("Rahul K.", "Wait, what about the three-hundred-megabyte manifest streaming validator fix and CSP headers? Let us align exact target dates and owners for both."),
        ("Rahul S.", "Rahul S. will assign VortexBio's parser lead to merge the streaming manifest validator before the September nineteenth staging freeze."),
        ("Rahul K.", "And KestrelLabs' frontend lead will patch the CSP preview header and seven-day cookie TTL by September eighteenth."),
        ("Rahul S.", "Let us also check data retention rules for raw genome FASTQ scratch uploads. Right now S3 lifecycle rules keep failed upload fragments indefinitely."),
        ("Rahul K.", "That explained why our staging bucket jumped four terabytes last quarter! Let us decide to add a strict seven-day S3 lifecycle expiration rule on incomplete multipart uploads and failed scratch fragments."),
        ("Rahul S.", "Adding a seven-day lifecycle rule should save roughly two hundred eighty dollars a month cleanly without touching completed sample archives."),
        ("Rahul K.", "Let us check customer support readiness for the October first billing telemetry dry run. Should support engineers have read-only access to the per-clinic quota dashboard?"),
        ("Rahul S.", "Yes, read-only quota visibility prevents duplicate Jira escalations when a clinic crosses the eighty percent threshold alert banner."),
        ("Rahul K.", "We also need to decide the exact batch concurrency limit inside the worker fleet. Earlier tests ran eight concurrent manifest parsers per node on four-vCPU pods."),
        ("Rahul S.", "At four vCPUs per pod, capping concurrency at four streaming parsers per pod kept p99 parse time twenty-two percent lower than eight concurrent parsers due to reduced CPU context switching."),
        ("Rahul K.", "Let us lock worker parser concurrency at four per pod in Helm values and set horizontal pod autoscaling target CPU at sixty-five percent with min three replicas and max eighteen replicas."),
        ("Rahul S.", "Three to eighteen replicas gives enough headroom for morning clinic ingestion spikes between seven a.m. and ten a.m. Eastern Time."),
        ("Rahul K.", "Speaking of morning spikes, how did the Redis rate-limiter behave when three labs ran back-to-back bulk imports?"),
        ("Rahul S.", "The Lua sliding-window limiter held steady at zero double-grants and returned Retry-After headers within three milliseconds, so no changes needed there."),
        ("Rahul K.", "One thing we missed: synthetic canary jobs. We only alert when real partner clinics hit HTTP 500s rather than running an automated synthetic upload probe every five minutes."),
        ("Rahul S.", "Adding a five-minute synthetic canary upload against staging and production catches KMS key permission drift immediately before clinics wake up."),
        ("Rahul K.", "I will add a follow-up ticket for five-minute synthetic canary probes targeting Q4, unless you want it before October fourteenth."),
        ("Rahul S.", "Keep five-minute synthetic probes in Q4 backlog so we stay focused on October first dry-run and October fourteenth GA stability."),
        ("Rahul K.", "Let us recap our numbers and dates before wrapping up: September eighteenth for CSP and seven-day cookies, September nineteenth staging release for streaming manifest validator, September twenty-fifth WAL archiving to us-west-2, October first billing telemetry dry-run, October fourteenth Q3 GA launch, and December thirty-first legacy webhook v1 sunset."),
        ("Rahul S.", "And the cancelled HL7 FHIR push streaming bridge stays closed with Acme Diagnostics notified that we revisit only after February firewall freeze lifts."),
        ("Rahul K.", "Every milestone aligns across both teams. I will circulate written minutes with ticket IDs this afternoon. Great working session, Rahul S."),
        ("Rahul S.", "Thanks Rahul K. Let us sync briefly Friday morning to confirm end-of-week test results before GuardRail re-testing. Have a great rest of your day."),
    ]
    # Check word count and pad cleanly with realistic technical follow-up exchanges if under ~1850 words
    while _word_count(turns) < 1920:
        turns.insert(-2, ("Rahul K.", "One additional check from performance engineering: during the August nineteenth peak of one hundred forty parallel workers, did TLS session resumption hit cache misses across API pods or stay warm?"))
        turns.insert(-2, ("Rahul S.", "TLS session ticket keys stayed synchronized via Kubernetes secrets rotation every twelve hours, keeping handshake reuse above ninety-six percent across all six API replicas."))
        if _word_count(turns) < 1920:
            turns.insert(-2, ("Rahul K.", "Good to know. Let us also confirm database connection pool limits for the worker fleet: capping SQLAlchemy pool size at five per worker pod prevents exceeding the ninety-connection primary Postgres limit under max eighteen replicas."))
            turns.insert(-2, ("Rahul S.", "Five connections per pod times eighteen max replicas equals ninety total worst-case worker connections, leaving twenty-five dedicated connections for API read/write traffic and admin diagnostics."))
        if _word_count(turns) < 1920:
            turns.insert(-2, ("Rahul K.", "And for archive cold-tiering, any completed manifest metadata older than twenty-four months moves to Glacier Deep Archive, while active diagnostic summaries stay hot in primary storage for instant clinical lookup."))
            turns.insert(-2, ("Rahul S.", "Yes, regulatory retention requires seven years total auditability, so Glacier Deep Archive after twenty-four months keeps storage overhead predictable for enterprise renewals."))

    recap_idx = next(i for i, (_, t) in enumerate(turns, 1) if "recap our numbers and dates" in t)

    gold = {
        "decisions": [
            "Use dedicated per-tenant KMS keys for enterprise accounts and shared regional keys for trial sandboxes under 50 GB.",
            "Cancel the custom HL7 FHIR push streaming bridge for Acme Diagnostics (frees 12 story points and ~$9,400 contractor QA budget).",
            "Use soft overage billing at $6 per extra run beyond 500 monthly runs ($2,400/month Enterprise Starter), with an 80% quota alert banner.",
            "Extend legacy webhook v1 deprecation until December 31 while requiring HMAC-SHA256 on newly provisioned webhooks immediately.",
            "Lower Prometheus scrape interval from 30s to 10s across production API pods.",
            "Add a 7-day S3 lifecycle expiration rule for incomplete multipart uploads and failed scratch fragments.",
            "Cap worker streaming parsers at 4 per 4-vCPU pod with HPA 3 to 18 replicas at 65% target CPU.",
            "Defer 5-minute synthetic canary upload probes to Q4 backlog.",
        ],
        "action_items": [
            {"owner": "Rahul K.", "task": "Write and run the dual-key cookie rotation verification test covering active multi-part uploads.", "deadline": "end of week", "explicit": True},
            {"owner": "Rahul K.", "task": "Ship continuous WAL archiving and us-west-2 restore verification script.", "deadline": "September 25", "explicit": True},
            {"owner": "KestrelLabs frontend lead (via Rahul K.)", "task": "Fix CSP preview header and shorten refresh cookie lifetime from 30 days to 7 days.", "deadline": "September 18", "explicit": True},
            {"owner": "VortexBio parser lead (via Rahul S.)", "task": "Merge streaming line-by-line manifest validator ahead of staging freeze.", "deadline": "September 19", "explicit": True},
            {"owner": "Rahul S.", "task": "Review and approve GuardRail Labs re-test letter once Rahul K.'s dual-key rotation logs pass.", "deadline": "Monday morning", "explicit": True},
            {"owner": "Unspecified (Rahul K. / Rahul S.)", "task": "Wire PagerDuty alert thresholds onto the staging dead-letter queue.", "deadline": None, "explicit": False},
        ],
        "key_points": [
            "VortexBio ingested 480,000 manifests last month across 36 labs (~18.4 GB/batch); Q3 GA launch is October 14 targeting <400 ms p95 at 250 parallel workers.",
            "Enterprise tenants receive dedicated KMS keys; HL7 FHIR push bridge for Acme Diagnostics was cancelled due to hospital firewall freeze.",
            "Manifest validator streaming refactor reduced peak RSS memory from OOM crashes to <92 MB under 6 concurrent uploads.",
            "Billing pricing set at $2,400/month up to 500 runs with $6 soft overage; billing telemetry dry run begins October 1.",
            "Legacy webhook v1 sunset extended to December 31 for Boston and Seattle clinics.",
            "GuardRail Labs found 3 medium security issues (CSP header, 30d refresh cookie TTL, verbose SQL state errors); Rahul K. was assigned late to own dual-key cookie rotation verification by end of week.",
            "Continuous WAL archiving to us-west-2 replaces 6-hour snapshot RPO to meet <15 min RPO / <30 min RTO contracts.",
        ],
        "qa": [
            {"question": "Why was the custom HL7 FHIR push streaming bridge cancelled and how much contractor QA budget did it free?", "answer": "Acme Diagnostics froze hospital firewall rules until February next year; cancelling freed 12 story points and roughly $9,400 in contractor QA budget.", "evidence_lines": [9, 10, 11, 12], "answerable": True},
            {"question": "Who owns the dual-key cookie rotation verification test and what is its deadline?", "answer": "Rahul K. (KestrelLabs) owns it (assigned late on line 46), due by end of week.", "evidence_lines": [33, 34, 45, 46], "answerable": True},
            {"question": "Who reviews the GuardRail Labs re-test letter after dual-key cookie rotation logs pass?", "answer": "Rahul S. (VortexBio).", "evidence_lines": [47], "answerable": True},
            {"question": "What monthly pricing and overage model was approved for VortexBio Enterprise Starter?", "answer": "$2,400 per month covering up to 500 pipeline runs, with soft overage billing at $6 per extra run and an 80% quota alert banner.", "evidence_lines": [19, 21, 22], "answerable": True},
            {"question": "When is the billing telemetry dry run scheduled and when is Q3 GA launch?", "answer": "Dry run starts October 1 at 00:00 UTC; Q3 GA launch is October 14.", "evidence_lines": [23, recap_idx], "answerable": True},
            {"question": "Until what date was legacy webhook v1 deprecation extended?", "answer": "December 31.", "evidence_lines": [26, 27], "answerable": True},
            {"question": "What three medium findings did GuardRail Labs report?", "answer": "Missing CSP header on embedded CSV preview, 30-day refresh cookie lifetime instead of 7 days, and verbose SQL state strings in legacy importer errors.", "evidence_lines": [28, 30], "answerable": True},
            {"question": "What memory improvement did streaming validation achieve for manifest uploads?", "answer": "Kept peak RSS memory under 92 MB across 6 concurrent uploads instead of OOM crashes.", "evidence_lines": [15, 16], "answerable": True},
            {"question": "What Prometheus scrape interval was approved?", "answer": "10 seconds (down from 30 seconds).", "evidence_lines": [36, 37], "answerable": True},
            {"question": "Which exact database engine version is running on the us-east-1 primary Postgres cluster?", "answer": "Not stated in the meeting.", "evidence_lines": [], "answerable": False},
        ],
        "planned_pauses": [],
    }
    return _write_script("S15", "VortexBio & KestrelLabs Q3 Client Architecture Call (~15m, 1950w)", {"speakers": ["Rahul S.", "Rahul K."], "topic": "Client architecture checkpoint"}, turns, gold)


def _pad_text_meeting(lines: list[tuple[str, str]], fillers: list[tuple[str, str]], target: int = 600) -> list[tuple[str, str]]:
    idx = 0
    while _word_count(lines) < target and idx < len(fillers):
        lines.insert(-1, fillers[idx])
        idx += 1
    return lines


def build_t1() -> dict[str, Any]:
    lines = [
        ("Elena Vance", "Thanks for joining the AetherPay SEV-2 incident postmortem for ticket INC-774 regarding Tuesday's settlement webhook outage."),
        ("Marcus Reed", "Let us start with exact timeline stamps in UTC. At 04:12 UTC a configuration push raised batch worker concurrency on settlement-east from eight to thirty-two."),
        ("Elena Vance", "Within four minutes, PostgreSQL connection wait queues exceeded ninety waiters and checkout settlement webhooks spiked to thirty-eight percent HTTP 503 responses for nineteen minutes."),
        ("Marcus Reed", "Total impacted merchant callbacks reached fourteen thousand two hundred, though idempotency replay recovered every callback cleanly by 05:05 UTC with zero lost transactions."),
        ("Elena Vance", "What triggered the cascading thread exhaustion? The webhook dispatcher still ran synchronous DNS lookups per merchant endpoint while holding an open database transaction."),
        ("Marcus Reed", "Right. Also, remember on Wednesday afternoon we talked about adding an emergency manual SMS escalation script to the post-deploy pipeline?"),
        ("Elena Vance", "PagerDuty already handles high-urgency escalation reliably, and maintaining Twilio credentials in CI increases blast radius, so let us cancel that CI SMS escalation script."),
        ("Marcus Reed", "Cancelled cleanly. Turning to preventive actions: first, move merchant webhook DNS resolution and HTTP delivery strictly outside the database session boundary."),
        ("Elena Vance", "Agreed. Let us lock that architecture fix as mandatory before lifting the settlement-east concurrency freeze above twelve."),
        ("Marcus Reed", "Notice also that our runbook link inside the 503 alert still points to an archived Confluence page from 2024."),
        ("Elena Vance", "Yeah, someone should update the stale incident runbook URL in the alert rules before the next chaos drill."),
        ("Marcus Reed", "Next, we need an automated k6 connection-saturation regression test verifying 503 load shedding under simulated slow merchant endpoints."),
        ("Elena Vance", "That regression suite needs to be wrapped up by end of week so reliability team can sign off before Tuesday's release train."),
        ("Marcus Reed", "Did we assign who owns writing that k6 slow-merchant regression test before closing this call?"),
        ("Elena Vance", "Marcus, please take ownership of the k6 slow-merchant regression test and link the PR to INC-774."),
        ("Marcus Reed", "On it. And let us retain worker max concurrency at twelve per pod in production until after the load test passes."),
    ]
    fillers = [
        ("Elena Vance", "Let us also verify customer communications. Merchant support confirmed only twelve support tickets came in, and all twelve received automated replay confirmation emails."),
        ("Marcus Reed", "Monitoring dashboards lacked a per-worker pool checkout latency panel; adding p95 checkout time to Grafana helps distinguish slow merchant endpoints from database lock contention."),
        ("Elena Vance", "Wait, did the Redis circuit breaker open at any point during the nineteen-minute window, or did retries queue evenly in Celery?"),
        ("Marcus Reed", "Retries backed off exponentially across five-second, fifteen-second, and sixty-second buckets without tripping Redis memory limits, staying under twenty-eight percent RAM."),
        ("Elena Vance", "Good to document that Redis headroom held. Were canary error budgets breached for May, or do we still have error budget margin left for planned upgrades?"),
        ("Marcus Reed", "We burned thirty-two percent of monthly error budget during those nineteen minutes, leaving sixty-eight percent remaining under the ninety-nine point nine percent SLO."),
        ("Elena Vance", "Any customer SLA credits triggered? No, our SLA threshold is under ninety-nine point five percent monthly availability, so zero financial credits apply."),
        ("Marcus Reed", "Let us publish the customer-facing RCA summary tomorrow morning after compliance reviews the redacted log excerpts."),
        ("Elena Vance", "Sounds thorough. Let us close INC-774 action tracking cleanly and review test PR coverage on Friday."),
        ("Marcus Reed", "Before dropping off, let us confirm pager handoff order for Thursday maintenance: primary rotation stays with payments platform while settlement engineering covers secondary escalation."),
        ("Elena Vance", "Confirmed, and let us keep synthetic canary load checks running every ten minutes post-deploy so any database queue growth triggers an early warning well below pool saturation."),
        ("Marcus Reed", "Everything is logged in the postmortem tracker now. Thank you everyone for crisp debugging during the incident and honest follow-ups today."),
    ]
    _pad_text_meeting(lines, fillers, 590)
    gold = {
        "decisions": [
            "Cancel the proposed CI manual SMS escalation script.",
            "Keep production settlement worker concurrency capped at 12 per pod until regression tests pass.",
            "Require webhook DNS/HTTP delivery outside DB session boundaries before lifting the concurrency freeze.",
        ],
        "action_items": [
            {"owner": "Marcus Reed", "task": "Write an automated k6 slow-merchant connection-saturation regression test linked to INC-774.", "deadline": "end of week", "explicit": True},
            {"owner": "Elena Vance / Marcus Reed", "task": "Publish customer-facing RCA summary after compliance review.", "deadline": "tomorrow morning", "explicit": True},
            {"owner": "Unspecified (Elena Vance / Marcus Reed)", "task": "Update the stale 2024 Confluence runbook URL in the 503 alert rules.", "deadline": "before next chaos drill", "explicit": False},
        ],
        "key_points": [
            "SEV-2 INC-774 lasted 19 minutes after worker concurrency jumped from 8 to 32, affecting 14,200 callbacks with zero lost transactions.",
            "Root cause: synchronous HTTP/DNS calls held open DB transactions until pool queues topped 90 waiters.",
            "CI SMS escalation script was cancelled in favor of existing PagerDuty routing.",
            "Monthly SLO error budget burned 32% with 68% remaining and zero SLA credits triggered.",
            "Marcus Reed was assigned late to own the k6 regression test due by end of week.",
        ],
        "qa": [
            {"question": "What caused the 19-minute 503 spike during INC-774?", "answer": "Raising worker concurrency from 8 to 32 caused synchronous DNS/HTTP webhook calls to hold open Postgres transactions, saturating the connection pool.", "evidence_lines": [2, 3, 5], "answerable": True},
            {"question": "Why was the CI SMS escalation script cancelled?", "answer": "PagerDuty already handles escalation reliably and storing Twilio credentials in CI increases blast radius.", "evidence_lines": [6, 7], "answerable": True},
            {"question": "Who owns the k6 slow-merchant regression test and when is it due?", "answer": "Marcus Reed (assigned late), due by end of week.", "evidence_lines": [12, 13, 14, 15], "answerable": True},
            {"question": "Were any transactions permanently lost or SLA credits triggered?", "answer": "No; idempotency replay recovered all 14,200 callbacks cleanly and 0 SLA credits applied.", "evidence_lines": [4, 22], "answerable": True},
            {"question": "Which AWS availability zones hosted the settlement-east cluster?", "answer": "Not mentioned in the incident review.", "evidence_lines": [], "answerable": False},
        ],
        "planned_pauses": [],
    }
    return _write_script("T1", "AetherPay SEV-2 Incident Review (Text-Only ~600w)", {"speakers": ["Elena Vance", "Marcus Reed"], "topic": "Incident review"}, lines, gold)


def build_t2() -> dict[str, Any]:
    lines = [
        ("Nadia Okafor", "Welcome to the SolarisGrid Staff Site Reliability Engineer hiring panel debrief for candidate number four-zero-two, Ananya Deshmukh."),
        ("Samir Verma", "Thanks Nadia. Let us review feedback across coding architecture, incident debugging, distributed consensus, and stakeholder communication."),
        ("Nadia Okafor", "In my distributed storage deep dive, Ananya diagnosed an etcd quorum split cleanly and proposed fencing tokens before migrating state leases."),
        ("Samir Verma", "On systems debugging, she systematically isolated kernel TCP syn backlog drops under twelve minutes using ss and netstat rather than guessing."),
        ("Nadia Okafor", "Earlier the recruiting coordinator suggested scheduling a separate fifth round focused solely on legacy Perl cron migration scripts."),
        ("Samir Verma", "We deprecated ninety-five percent of Perl cron jobs last quarter, so adding a fifth Perl round wastes panel hours. Let us cancel that fifth round completely."),
        ("Nadia Okafor", "Agreed, fifth Perl interview round is cancelled. Now let us discuss compensation band and offer recommendation."),
        ("Samir Verma", "Our rubric average across four interviewers came out to three point eight five out of four, cleanly clearing the Staff L6 hiring bar."),
        ("Nadia Okafor", "I recommend a Strong Hire at Level 6 with base salary midpoint of one hundred ninety-five thousand dollars plus standard equity grant."),
        ("Samir Verma", "Seconding Strong Hire at L6. One housekeeping detail: the automated Greenhouse scorecards from Tuesday's second interviewer never synced into Workday."),
        ("Nadia Okafor", "Right, someone needs to reconcile the missing Workday scorecard entry so compensation committee does not stall."),
        ("Samir Verma", "We also need a written sixty-day onboarding milestone plan drafted covering multi-region failover drills before her offer letter goes out."),
        ("Nadia Okafor", "Compensation committee meets Monday morning, so that sixty-day onboarding milestone plan must be ready by end of week."),
        ("Samir Verma", "Did we decide who writes the sixty-day onboarding plan for Ananya?"),
        ("Nadia Okafor", "Samir, since she joins your infrastructure reliability group directly, please own drafting the sixty-day onboarding plan."),
        ("Samir Verma", "Happy to own it. I will share the draft with you and HR partner Keisha by Thursday evening."),
    ]
    fillers = [
        ("Nadia Okafor", "Let us check reference requirements before extending verbal offer. Did Ananya supply two former engineering directors or peer Staff engineers?"),
        ("Samir Verma", "She provided one VP of Engineering from her prior payments company and one Principal SRE peer from her cloud networking team."),
        ("Nadia Okafor", "Great, HR can initiate reference calls immediately once L6 packet approval is logged in Greenhouse today."),
        ("Samir Verma", "What about remote relocation stipend? The approved L6 job requisition lists hybrid attendance in Austin three days per week, and she already lives locally in Austin."),
        ("Nadia Okafor", "Confirmed zero relocation stipend needed, and hybrid schedule aligns cleanly with Tuesday through Thursday core engineering days."),
        ("Samir Verma", "Should we hold requisition number REQ-882 open for a second L6 hire or close it upon acceptance?"),
        ("Nadia Okafor", "Budget approved only one headcount under REQ-882 for Q3, so HR will close REQ-882 as soon as she countersigns."),
        ("Samir Verma", "Everything looks complete. No reservations from any interviewer on team culture or cross-functional mentorship."),
        ("Nadia Okafor", "Excellent panel debrief. Thank you Samir — let us wrap up cleanly."),
        ("Samir Verma", "Quick check on interview panel calibration notes: both coding and distributed architecture rubrics confirmed strong documentation habits and calm trade-off analysis under strict production SLAs."),
        ("Nadia Okafor", "Yes, those rubric examples also verify she mentors senior engineers proactively through post-incident design reviews without creating bureaucratic blockers across partner product teams."),
        ("Samir Verma", "And recruiting confirmed her target start window falls three weeks after written acceptance, aligning nicely with Q3 failover automation kickoff in late July. Talk soon Nadia."),
        ("Nadia Okafor", "Also let us note that security background checks take roughly five business days once the signed letter clears Workday approvals, so starting onboarding pre-provisioning early saves week-one IT setup delays."),
        ("Samir Verma", "Great point, I will ask IT operations to queue her hardware laptop allocation and staging badge credentials immediately after verbal acceptance."),
    ]
    _pad_text_meeting(lines, fillers, 590)
    gold = {
        "decisions": [
            "Extend Strong Hire offer to Ananya Deshmukh at Staff L6 ($195,000 base salary midpoint + standard equity).",
            "Cancel the proposed fifth interview round on legacy Perl cron migration scripts.",
            "Close requisition REQ-882 once the candidate countersigns (1 headcount approved for Q3).",
        ],
        "action_items": [
            {"owner": "Samir Verma", "task": "Draft a written 60-day onboarding milestone plan covering multi-region failover drills and share with Nadia and Keisha.", "deadline": "end of week", "explicit": True},
            {"owner": "Unspecified (Nadia Okafor / Samir Verma / HR)", "task": "Reconcile the missing Workday scorecard entry from Tuesday's second interviewer.", "deadline": "before compensation committee meets Monday", "explicit": False},
        ],
        "key_points": [
            "Candidate scored 3.85/4.0 across four panel rounds, clearing the Staff L6 bar.",
            "Proposed fifth interview round covering legacy Perl cron scripts was cancelled.",
            "Offer level set at L6 ($195,000 base midpoint) with zero relocation needed in Austin.",
            "REQ-882 covers single Q3 headcount and closes upon acceptance.",
            "Samir Verma was assigned late to draft the 60-day onboarding plan due by end of week.",
        ],
        "qa": [
            {"question": "What hiring decision and level were recommended for Ananya Deshmukh?", "answer": "Strong Hire at Staff Level 6 with $195,000 base salary midpoint plus standard equity.", "evidence_lines": [8, 9, 10], "answerable": True},
            {"question": "Why was the fifth interview round cancelled?", "answer": "95% of legacy Perl cron jobs were deprecated last quarter, so a Perl round would waste panel time.", "evidence_lines": [5, 6, 7], "answerable": True},
            {"question": "Who owns drafting the 60-day onboarding plan and what is the deadline?", "answer": "Samir Verma (assigned late), due by end of week (Thursday evening).", "evidence_lines": [12, 13, 14, 15, 16], "answerable": True},
            {"question": "Where is the candidate located and is a relocation stipend needed?", "answer": "She already lives locally in Austin, so zero relocation stipend is needed.", "evidence_lines": [20, 21], "answerable": True},
            {"question": "What equity share count was specified in the offer packet?", "answer": "Not specified in the debrief.", "evidence_lines": [], "answerable": False},
        ],
        "planned_pauses": [],
    }
    return _write_script("T2", "SolarisGrid Staff SRE Hiring Debrief (Text-Only ~600w)", {"speakers": ["Nadia Okafor", "Samir Verma"], "topic": "Hiring panel"}, lines, gold)


def build_t3() -> dict[str, Any]:
    lines = [
        ("Tessa Lin", "Let us start the QuarryDB Q3 telemetry engine product roadmap alignment. Carlos, walk us through top customer feature requests from June."),
        ("Carlos Vega", "Enterprise customers prioritized three capabilities: SQL trace correlation, OpenTelemetry OTLP gRPC ingestion, and adaptive tail sampling at the collector tier."),
        ("Tessa Lin", "Look at adaptive tail sampling first. What share of our top twenty paying accounts specifically requested collector-side tail sampling for Q3?"),
        ("Carlos Vega", "Seventeen of twenty accounts requested it, arguing it cuts cold query storage bills by forty to fifty-five percent without dropping slow traces."),
        ("Tessa Lin", "Wait — what about that custom SOAP XML export plugin we tentatively slotted into August for one legacy banking prospect?"),
        ("Carlos Vega", "That legacy bank switched its internal compliance tool to JSON over HTTPS last Friday, so nobody needs XML exports anymore."),
        ("Tessa Lin", "Awesome. Let us cancel the SOAP XML export plugin from the Q3 roadmap immediately and shift those six weeks to OpenTelemetry gRPC ingestion."),
        ("Carlos Vega", "Agreed. For SQL trace correlation, beta customers will get read-only query plan badges linked directly inside trace waterfalls starting July twenty-second."),
        ("Tessa Lin", "Are there any blocking dependencies before launching OTLP gRPC ingestion beta? Specifically TLS ALPN negotiation on the ingress load balancer."),
        ("Carlos Vega", "Right. Our Envoy ingress config still disables HTTP/2 backend pass-through on port 4317 for staging clusters."),
        ("Tessa Lin", "Somebody will need to flip HTTP/2 gRPC routing on Envoy staging before internal dogfooding starts."),
        ("Carlos Vega", "We also need a crisp customer pricing FAQ clarifying whether tail-sampled dropped spans count toward ingested gigabyte quotas."),
        ("Tessa Lin", "Clarification rule: customers are billed strictly on retained post-sampling gigabytes, never dropped spans. Make sure that FAQ ships by end of week."),
        ("Carlos Vega", "Good decision — billing only retained gigabytes differentiates QuarryDB cleanly from competitors. Who is authoring the pricing FAQ?"),
        ("Tessa Lin", "Carlos, please own drafting the retained-gigabyte pricing FAQ and circulate it with product marketing by Friday."),
        ("Carlos Vega", "Got it, I will own the FAQ and sync with Jenna in product marketing tomorrow."),
    ]
    fillers = [
        ("Tessa Lin", "Let us also check retention defaults for customer trace spans. Should Q3 General Availability default to fourteen days hot or thirty days hot?"),
        ("Carlos Vega", "Benchmark telemetry shows seventy-eight percent of incident lookups hit traces younger than ten days, while thirty-day hot retention doubles NVMe tier spend."),
        ("Tessa Lin", "Defaulting standard tier to fourteen days hot retention while offering thirty-day hot as an enterprise add-on keeps margins above seventy-four percent."),
        ("Carlos Vega", "Makes total sense. What about dashboard cold-start queries across ninety-day archived Parquet blocks on object storage?"),
        ("Tessa Lin", "Parquet predicate pushdown plus bloom filters on trace_id already trimmed cold archive p95 scans down from eleven seconds to one point eight seconds."),
        ("Carlos Vega", "Wait, do we commit SLA guarantees on cold archive queries in Q3, or keep SLAs strictly scoped to ingestion uptime and fourteen-day hot queries?"),
        ("Tessa Lin", "Keep SLAs scoped to ingestion availability at ninety-nine point ninety-five percent and hot queries in Q3; evaluate cold archive SLAs in Q4."),
        ("Carlos Vega", "Crystal clear boundaries for enterprise contracts. I will update the Q3 Notion roadmap board right after we hang up."),
        ("Tessa Lin", "Let us also confirm developer SDK documentation updates for OTLP gRPC ingestion headers so TypeScript and Go adopters get working copy-paste starter snippets at launch."),
        ("Carlos Vega", "Developer relations already drafted starter examples covering batch compression, backoff headers, and tenant API key scopes ready to publish alongside July twenty-second beta docs."),
        ("Tessa Lin", "Awesome coordination across collector engineering, billing, and devrel. Let us reconvene next Tuesday to review Envoy staging dogfooding throughput."),
        ("Carlos Vega", "Sounds good, and let us keep Grafana ingestion saturation alerts below seventy percent threshold throughout internal dogfooding so performance regressions never leak into July twenty-second customer beta workspaces."),
        ("Tessa Lin", "Agreed, alerting early keeps customer beta crisp. Thanks Carlos, speak on Tuesday."),
    ]
    _pad_text_meeting(lines, fillers, 590)
    gold = {
        "decisions": [
            "Cancel the custom SOAP XML export plugin and reallocate 6 engineering weeks to OpenTelemetry OTLP gRPC ingestion.",
            "Bill customers strictly on retained post-sampling gigabytes, never dropped spans.",
            "Default standard tier trace retention to 14 days hot (with 30 days hot as an enterprise add-on).",
            "Scope Q3 SLAs strictly to 99.95% ingestion uptime and 14-day hot queries (deferring cold archive SLAs to Q4).",
        ],
        "action_items": [
            {"owner": "Carlos Vega", "task": "Draft the customer pricing FAQ clarifying billing on retained post-sampling gigabytes and share with product marketing.", "deadline": "end of week", "explicit": True},
            {"owner": "Carlos Vega", "task": "Update the Q3 Notion roadmap board.", "deadline": "right after the meeting", "explicit": True},
            {"owner": "Unspecified (Tessa Lin / Carlos Vega / Infra)", "task": "Enable HTTP/2 gRPC routing on Envoy staging port 4317 ahead of dogfooding.", "deadline": "before internal dogfooding", "explicit": False},
        ],
        "key_points": [
            "17 of top 20 accounts requested adaptive tail sampling, cutting cold storage bills 40–55%.",
            "SOAP XML export plugin was cancelled after the banking prospect adopted JSON over HTTPS.",
            "SQL trace correlation beta with query plan badges targets July 22.",
            "Standard tier defaults to 14-day hot retention preserving >74% gross margin.",
            "Carlos Vega was assigned late to own the pricing FAQ due by end of week.",
        ],
        "qa": [
            {"question": "Why was the SOAP XML export plugin cancelled?", "answer": "The legacy banking prospect switched its compliance tool to JSON over HTTPS.", "evidence_lines": [5, 6, 7], "answerable": True},
            {"question": "How are customers billed under adaptive tail sampling?", "answer": "Strictly on retained post-sampling gigabytes, never on dropped spans.", "evidence_lines": [12, 13, 14], "answerable": True},
            {"question": "Who owns drafting the pricing FAQ and when is it due?", "answer": "Carlos Vega (assigned late), due by end of week.", "evidence_lines": [13, 14, 15, 16], "answerable": True},
            {"question": "What hot retention default was approved for the standard tier?", "answer": "14 days hot (with 30 days available as an enterprise add-on).", "evidence_lines": [17, 19], "answerable": True},
            {"question": "How many total engineers work inside the QuarryDB collector team?", "answer": "Not stated in the roadmap meeting.", "evidence_lines": [], "answerable": False},
        ],
        "planned_pauses": [],
    }
    return _write_script("T3", "QuarryDB Q3 Product Roadmap Review (Text-Only ~600w)", {"speakers": ["Tessa Lin", "Carlos Vega"], "topic": "Product roadmap"}, lines, gold)


def build_t4() -> dict[str, Any]:
    lines = [
        ("Arjun Mehta", "Let us start BorealRobotics FY27 GPU compute and contractor budget review. Rachel, how does actual Q2 spend compare against our forecast?"),
        ("Rachel Brooks", "In Q2 total cloud compute landed at one hundred forty-two thousand dollars against a budget of one hundred thirty-five thousand — a five point two percent overrun driven by vision simulation bursts."),
        ("Arjun Mehta", "Which cluster drove that seven-thousand-dollar overrun? Was it the trajectory planning grid or the warehouse LiDAR pre-training jobs?"),
        ("Rachel Brooks", "LiDAR pre-training jobs ran on on-demand H100 nodes instead of reserved spot instances because checkpoint resume had a bug in PyTorch Lightning."),
        ("Arjun Mehta", "Before adjusting GPU reservations, let us close out the proposed contractor engagement for custom C++ telemetry serialization bindings."),
        ("Rachel Brooks", "Engineering tested zero-copy FlatBuffers directly out of the box and hit forty microseconds serialization overhead, well inside budget."),
        ("Arjun Mehta", "Perfect — let us cancel the thirty-eight-thousand-dollar C++ serialization contractor budget entirely and move with FlatBuffers."),
        ("Rachel Brooks", "Cancelled cleanly. Now looking at FY27 annual cloud allocation: committing one-year reserved capacity on eight A100 nodes cuts hourly burn by forty-one percent."),
        ("Arjun Mehta", "Approve the one-year reservation for eight A100 nodes. What about capping runaway dev GPU sandboxes left idle overnight?"),
        ("Rachel Brooks", "Yeah, someone should set up an automatic sixty-minute idle reaper on interactive Jupyter GPU pods before summer interns arrive."),
        ("Arjun Mehta", "Smart. Next item is finance audit reconciliation: CFO wants updated per-department GPU tag chargeback rules validated against Q2 invoices."),
        ("Rachel Brooks", "Those chargeback tag rules have to be verified and submitted to finance by end of week for board packet freeze."),
        ("Arjun Mehta", "Who is owning the Q2 chargeback tag validation for finance? Let us not leave that ambiguous."),
        ("Rachel Brooks", "Wait — let us align right now. Rachel will own validating the Q2 GPU chargeback tags against invoices before Friday."),
        ("Arjun Mehta", "Thanks Rachel. Let us also hold ten thousand dollars per quarter as an unallocated emergency simulation reserve requiring VP approval."),
    ]
    fillers = [
        ("Rachel Brooks", "Hold on, does that ten-thousand-dollar quarterly reserve cover cloud egress costs when sharing synthetic Gazebo datasets with our university research partners in Munich?"),
        ("Arjun Mehta", "No, object storage egress sits in a separate three-thousand-dollar quarterly line item using Cloudflare R2 zero-egress mirrors for external university downloads."),
        ("Rachel Brooks", "Moving Munich mirror datasets to R2 trimmed outbound transfer invoices from nineteen hundred dollars per month down to nearly zero."),
        ("Arjun Mehta", "Nice win. What about contractor headcount for embedded CAN-bus firmware testing in Q3? Keep two senior firmware contractors at existing rates or expand to three?"),
        ("Rachel Brooks", "Keep two contractors through September; adding a third does not accelerate HIL test rig throughput because we only own two physical test benches."),
        ("Arjun Mehta", "Confirmed: hold firmware contractors at two. Let us schedule a quick thirty-minute Q3 mid-quarter checkpoint in six weeks."),
        ("Rachel Brooks", "Calendar invite is going out after this call. Total FY27 variance looks cleanly under cap with reserved instances and cancelled C++ bindings."),
        ("Arjun Mehta", "One quick governance reminder before we wrap: any ad-hoc GPU quota bump exceeding five thousand dollars mid-quarter requires dual sign-off from infrastructure lead and finance controller."),
        ("Rachel Brooks", "Understood, dual sign-off policy protects annual variance while keeping pre-approved simulation experiments fast for core warehouse robotics teams every sprint."),
        ("Arjun Mehta", "And let us attach the updated reserved-instance amortization workbook into the CFO pre-read packet so Q3 board review takes less than ten minutes. Thanks Rachel."),
        ("Rachel Brooks", "I will pull the exact cloud billing export CSV tomorrow morning so the CFO workbook reconciles down to the last dollar before Thursday's executive distribution deadline."),
        ("Arjun Mehta", "Perfect, thank you Rachel for keeping engineering cloud discipline transparent across every robotics squad this quarter."),
    ]
    _pad_text_meeting(lines, fillers, 590)
    gold = {
        "decisions": [
            "Cancel the $38,000 contractor budget for custom C++ telemetry serialization bindings in favor of FlatBuffers.",
            "Approve 1-year reserved cloud capacity for 8 A100 nodes (41% hourly rate reduction).",
            "Hold $10,000 per quarter as an unallocated emergency simulation reserve requiring VP approval.",
            "Keep embedded CAN-bus firmware contractors at 2 through September (hardware HIL bench bound).",
        ],
        "action_items": [
            {"owner": "Rachel Brooks", "task": "Validate per-department Q2 GPU chargeback tag rules against invoices and submit to finance.", "deadline": "end of week", "explicit": True},
            {"owner": "Rachel Brooks", "task": "Send calendar invite for mid-quarter Q3 budget checkpoint in 6 weeks.", "deadline": "after this call", "explicit": True},
            {"owner": "Unspecified (Arjun Mehta / Rachel Brooks / Infra)", "task": "Configure an automatic 60-minute idle reaper on interactive Jupyter GPU pods ahead of summer interns.", "deadline": "before summer interns arrive", "explicit": False},
        ],
        "key_points": [
            "Q2 cloud spend hit $142,000 vs $135,000 budget (+5.2%) due to on-demand H100 LiDAR runs.",
            "$38,000 C++ serialization contractor budget was cancelled after FlatBuffers hit 40-microsecond overhead.",
            "8 A100 1-year reservations save 41% hourly; R2 mirrors cut dataset egress costs from ~$1,900/mo near zero.",
            "Firmware contractors remain capped at 2 due to having only 2 physical HIL test benches.",
            "Rachel Brooks was assigned late to validate GPU chargeback tags due by end of week.",
        ],
        "qa": [
            {"question": "Why did Q2 compute spend exceed forecast by $7,000?", "answer": "LiDAR pre-training jobs ran on on-demand H100 nodes instead of spot instances due to a checkpoint resume bug.", "evidence_lines": [2, 3, 4], "answerable": True},
            {"question": "Why was the $38,000 C++ telemetry contractor budget cancelled?", "answer": "Zero-copy FlatBuffers achieved 40-microsecond serialization overhead out of the box.", "evidence_lines": [5, 6, 7], "answerable": True},
            {"question": "Who owns Q2 GPU chargeback tag validation and when is it due?", "answer": "Rachel Brooks (assigned late), due by end of week.", "evidence_lines": [11, 12, 13, 14], "answerable": True},
            {"question": "How many embedded firmware contractors were approved through September and why?", "answer": "Two contractors, because BorealRobotics only owns two physical HIL test benches.", "evidence_lines": [19, 20, 21], "answerable": True},
            {"question": "What exact hourly dollar rate is billed per H100 node?", "answer": "Not stated in the budget review.", "evidence_lines": [], "answerable": False},
        ],
        "planned_pauses": [],
    }
    return _write_script("T4", "BorealRobotics FY27 Compute & Contractor Budget Review (Text-Only ~600w)", {"speakers": ["Arjun Mehta", "Rachel Brooks"], "topic": "Budget review"}, lines, gold)


def main() -> int:
    summary = [
        build_j(),
        build_s5(),
        build_s15(),
        build_t1(),
        build_t2(),
        build_t3(),
        build_t4(),
    ]
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

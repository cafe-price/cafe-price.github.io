"""Recheck existing offers; search absence never means sold out.

State and request timestamps must travel with the repository between workers.
Exact offers have priority; vetted replacements start a separate history.
"""
from __future__ import annotations

import json
import copy
import os
import re
import sys
import time
import urllib.error
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import fetch_cafe_deals as core
import refresh_metrics as metrics
import retry_queries
import recovery_policy

STATE_PATH = core.ROOT / "data" / "refresh_state.json"
STALE_HOURS = 24
# Current /products/search docs (verified 2026-11-27): 50 requests/minute.
# Deliberately much lower; old discovery commands retain their legacy limit.
MINUTE_CAP = 8
DAY_CAP = 3000  # local guard, NOT an official quota; 4 x 600 plus delay/manual headroom
RUN_CAP = 600


class ApiResponseError(ValueError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


def safe_error_text(value, access, secret):
    text = str(value or '')
    for credential in (access, secret):
        if credential:
            text = text.replace(credential, '[redacted]')
    text = re.sub(r'https?://\S+', '[url omitted]', text)
    text = re.sub(r'(?i)(authorization|signature|access[_-]?key|secret[_-]?key|token)\s*[:=]\s*[^\s,;]+', r'\1=[redacted]', text)
    return text[:400]


def retained_usage(usage, now):
    # Keep future timestamps too: clock skew must not erase reservations.
    return [stamp for stamp in usage if now - stamp < timedelta(hours=24)]


def budget_wait(usage, now):
    recent = [stamp for stamp in usage if now - stamp < timedelta(seconds=61)]
    if len(retained_usage(usage, now)) >= DAY_CAP:
        return None
    pace = core.pace_wait(usage, now)
    if len(recent) >= MINUTE_CAP:
        pace = max(pace, (sorted(recent)[-MINUTE_CAP] + timedelta(seconds=61) - now).total_seconds())
    return max(0, pace)


def parse_at(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M KST").replace(tzinfo=core.KST)
    except (TypeError, ValueError):
        return None


def last_checked(deal):
    # Never use the file's updatedAt as a product observation.
    candidates = [deal.get("lastCheckedAt")]
    candidates += [p[0] for p in deal.get("priceHistory", []) if len(p) >= 2 and p[1]]
    valid = [x for x in candidates if parse_at(x)]
    return max(valid) if valid else None


def load_state():
    if not STATE_PATH.exists():
        return {"products": {}}
    state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    state.setdefault("products", {})
    return state


def save_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(STATE_PATH)


@contextmanager
def collection_lock():
    """OS lock releases even on process crash; serialize local manual runs too."""
    path = core.ROOT / "scripts" / ".collection.lock"
    with path.open("a+b") as handle:
        handle.seek(0)
        handle.write(b"0")
        handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def search_query(deal, attempts):
    name = re.sub(r"\s+", " ", deal.get("productName", "").replace(",", " ")).strip()
    if len(name) > 50:
        # Long marketing titles used to truncate the quantity at the end,
        # making a different pack the top result. Keep both ends at word edges.
        prefix = name[:30].rsplit(" ", 1)[0]
        suffix = name[-19:].split(" ", 1)[-1]
        name = prefix + " " + suffix
    # Retry a different query, without permanently abandoning missing offers.
    original = str(deal.get("query") or "").strip()
    return (original if attempts % 2 and original else name)[:50].strip()


def plan(deals, state, limit, now, full_sweep=False, excluded_ids=None):
    floor = datetime.min.replace(tzinfo=timezone.utc)
    eligible = []
    confirmed_today = metrics.observed_ids(deals, metrics.day_key(now))
    for deal in deals:
        if not deal.get("productId") or not deal.get("productName"):
            continue
        record = state["products"].get(str(deal["productId"]), {})
        if str(deal["productId"]) in (excluded_ids or set()):
            continue
        if not full_sweep and str(deal["productId"]) in confirmed_today and deal.get("refreshStatus", "ok") == "ok":
            continue
        checked = parse_at(last_checked(deal))
        attempted = parse_at(record.get("lastAttemptAt"))
        # Missing offers remain eligible for a later sweep, including next day.
        delay = 4
        if not full_sweep and attempted and now - attempted < timedelta(hours=delay):
            continue
        eligible.append((attempted or checked or floor, checked or floor, str(deal["productId"]), deal))
    eligible.sort(key=lambda x: x[:3])
    return [x[3] for x in eligible[:limit]]


def choose_search(deals, state, now, used_queries, group_turn, full_sweep=False, excluded_ids=None):
    """Alternate shared original queries and exact names; never repeat a run query."""
    candidates = plan(deals, state, len(deals), now, full_sweep, excluded_ids)
    today = metrics.day_key(now)
    used_queries = used_queries | ({r["query"] for r in state.get("metrics", {}).get("requests", [])
                                   if r["at"].startswith(today) and r["status"] != "api_error"}
                                   if not full_sweep else set())
    group_used = ({r["query"] for r in state.get("metrics", {}).get("requests", [])
                   if r["at"].startswith(today) and r["strategy"] == "group"}
                  if not full_sweep else set())
    if group_turn:
        # Reuse queries that actually found exact offers, not just their target.
        # The latest normal response replaces older evidence (ranking can change).
        learned = {}
        for d in candidates:
            for entry in saved_queries(d, state):
                learned.setdefault(entry, set()).add(str(d["productId"]))
        for event in state.get("metrics", {}).get("requests", []):
            if event["status"] not in ("api_error", "interrupted"):
                learned[event["query"]] = set(event["observedIds"])
        ranked = []
        for q, ids in learned.items():
            members = [d for d in candidates if str(d["productId"]) in ids]
            if members and q not in used_queries:
                ranked.append((-len(members), candidates.index(members[0]), q, members[0]))
        if ranked:
            _, _, q, target = min(ranked, key=lambda row: row[:3])
            return target, q, "learned"
        groups = {}
        for d in candidates:
            q = str(d.get("query") or "").strip()[:50].strip()
            if q:
                groups.setdefault(q, []).append(d)
        for q, members in groups.items():
            if len(members) >= 2 and q not in used_queries and q not in group_used:
                return members[0], q, "group"
    for d in candidates:
        attempts = state["products"].get(str(d["productId"]), {}).get("attempts", 0)
        for q in (*saved_queries(d, state), *retry_queries.variants(d), search_query(d, 0)):
            if q and q not in used_queries:
                return d, q, "individual"
    # Every full sweep includes duplicate listing names too. Reuse across
    # separate scheduled sweeps is intentional; deduplicate within this run.
    if full_sweep and candidates:
        d = candidates[0]
        return d, search_query(d, 0), "audit_duplicate"
    return None


def saved_queries(deal, state):
    lookup = state["products"].get(str(deal["productId"]), {}).get("lookup", {})
    if lookup.get("vendorItemId") != core.vendor_item_id(deal):
        return []
    return [entry["query"] for entry in lookup.get("queries", [])]


def remember_success(deal, state, query, at):
    """Durable proven queries + exact IDs; a saved URL is not a price endpoint."""
    pid, vid = str(deal["productId"]), core.vendor_item_id(deal)
    record = state["products"].setdefault(pid, {})
    old = record.get("lookup", {})
    entries = old.get("queries", []) if old.get("vendorItemId") == vid else []
    current = next((entry for entry in entries if entry["query"] == query), {})
    entry = {"query": query, "lastSuccessAt": at, "successes": current.get("successes", 0) + 1}
    parts = urllib.parse.parse_qs(urllib.parse.urlparse(deal.get("productUrl", "")).query)
    item_id = parts.get("itemId", [""])[0]
    params = {k: v for k, v in {"itemId": item_id, "vendorItemId": vid}.items() if v}
    record["lookup"] = {"productId": pid, "vendorItemId": vid, "itemId": item_id,
                        "productName": deal["productName"], "productUrl": deal.get("productUrl"),
                        "canonicalUrl": f"https://www.coupang.com/vp/products/{pid}?" + urllib.parse.urlencode(params),
                        "lastSuccessAt": at, "queries": [entry] + [e for e in entries if e["query"] != query][:4]}


def save_run_report(deals, run, outcomes, observed, original_prices, finished=False, reason=None):
    rows = [{"productId": str(d["productId"]), "vendorItemId": core.vendor_item_id(d),
             "productName": d["productName"], "productUrl": d.get("productUrl"),
             "status": "ok" if str(d["productId"]) in observed else outcomes.get(str(d["productId"]), "not_attempted"),
             "lastCheckedAt": d.get("lastCheckedAt"), "price": d.get("productPrice"),
             "previousPrice": original_prices[str(d["productId"])]} for d in deals]
    report = dict(run, finished=finished, finishedAt=core.kst_str(datetime.now(timezone.utc)) if finished else None,
                  stopReason=reason, total=len(deals), confirmed=len(observed),
                  priceChanged=sum(r["status"] == "ok" and r["price"] != r["previousPrice"] for r in rows),
                  unconfirmed=len(deals)-len(observed), products=rows)
    not_attempted = sum(r["status"] == "not_attempted" for r in rows)
    report.update(examined=len(rows)-not_attempted, notAttempted=not_attempted)
    if run.get("targetIds") is not None:
        scope = set(run["targetIds"])
        report.update(targetCount=len(scope), targetConfirmed=len(observed & scope),
                      targetUnconfirmed=len(scope - observed))
    path = core.ROOT / "data" / "latest_refresh_run.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# Verified alternate offers from recent official search observations.
# Keyed by the original option so a successful switch does not oscillate.
OPTION_REPLACEMENTS = {
    ("8989925820", "96035031994"): ("95384722170", "190ml×80"),
    ("8989596765", "93308399629"): ("93353984247", "1,000ml×3"),
    ("9750439608", "96116420969"): ("96116420966", "1,000g×10"),
    ("7380505327", "88885581346"): ("88372649391", "1,000g"),
    ("9414756963", "94942044040"): ("94933244983", "500g"),
    ("7802188371", "91935977351"): ("91930272335", "1,000g"),
    ("8244145059", "92725647410"): ("96427094059", "770g×2"),
    ("7842466284", "96221545965"): ("3124578098", "100g"),
    ("9637013331", "95935933059"): ("95727464677", "1,000개입"),
}


def apply_option_replacement(deal, items, at, hist):
    pid = str(deal["productId"])
    old_vid = core.vendor_item_id(deal)
    rule = OPTION_REPLACEMENTS.get((pid, old_vid))
    if not rule:
        return "option_mismatch"
    replacement_vid, expected_pack = rule
    for item in items:
        if str(item.get("productId")) != pid or core.vendor_item_id(item) != replacement_vid:
            continue
        link = item.get("productUrl") or ""
        parsed = urllib.parse.urlsplit(link)
        params = urllib.parse.parse_qs(parsed.query)
        if (parsed.scheme != "https" or parsed.hostname != "link.coupang.com"
                or params.get("pageKey") != [pid]
                or params.get("vendorItemId") != [replacement_vid]
                or not params.get("itemId")):
            continue
        name = item.get("productName") or ""
        bases = core.BASIS_BASES.get(deal.get("unitBasis"), ["100ml", "100g", "개당"])
        _, _, pack = core.calc_unit_price(name, 10000, bases, deal.get("category"))
        if pack != expected_pack:
            continue
        trial = dict(deal, vendorItemId=replacement_vid)
        # No old option history, discount comparisons, images, or shipping data
        # can carry over to a new vendor option.
        for key in ("avgPrice", "minPrice", "maxPrice", "priceCount", "discountRate",
                    "uniqueDays", "dailyHistory", "priceHistory", "productImage",
                    "isFreeShipping"):
            trial.pop(key, None)
        new_history = {"products": {}}
        result = apply_result(trial, [item], at, new_history, source="확인된 대체 옵션")
        if result != "ok":
            continue
        history = hist["products"].get(pid)
        if history is not None:
            hist.setdefault("archivedOptions", {}).setdefault(pid, {})[old_vid] = history
        hist["products"][pid] = new_history["products"][pid]
        trial["previousVendorItemId"] = old_vid
        trial["optionChangedAt"] = at
        deal.clear()
        deal.update(trial)
        return "ok"
    return "option_mismatch"


def exact_offer(stored, item):
    if str(stored.get("productId")) != str(item.get("productId")):
        return False
    a, b = core.vendor_item_id(stored), core.vendor_item_id(item)
    if a:
        return bool(b and a == b)
    name = core.option_name_key(stored)
    return bool(name and name == core.option_name_key(item))


def apply_result(deal, items, at, hist, source="기존 상품 재확인"):
    matches = [item for item in items if exact_offer(deal, item)]
    if not matches:
        same_page = any(str(x.get("productId")) == str(deal["productId"]) for x in items)
        return "option_mismatch" if same_page else "not_found"
    item = matches[0]
    try:
        price = int(item.get("productPrice") or 0)
    except (TypeError, ValueError):
        return "invalid_price"
    if price <= 0:
        return "invalid_price"
    name = item.get("productName") or deal["productName"]
    bases = core.BASIS_BASES.get(deal.get("unitBasis"), ["100ml", "100g", "개당"])
    unit, basis, pack = core.calc_unit_price(name, price, bases, deal.get("category"))
    # Price observation and quantity parsing are separate facts. A matching
    # offer's valid price must not be discarded because its title omits units.
    # Never carry the old unit price forward alongside a newly observed price.
    deal.update(productName=name, productPrice=price, unitPrice=round(unit) if unit else None,
                unitBasis=basis, packNote=pack, isRocket=item.get("isRocket"),
                lastCheckedAt=at, refreshStatus="ok", unitStatus="ok" if unit else "unconfirmed")
    for field in ("productUrl", "productImage", "vendorItemId", "isFreeShipping"):
        if item.get(field) is not None and item.get(field) != "":
            deal[field] = item[field]
    core.with_vendor_item_id(deal)
    core.add_observation(hist, deal, at, source)
    return "ok"


def freshness_stats(deals, now):
    fresh = sum(1 for d in deals if parse_at(last_checked(d))
                and timedelta(0) <= now - parse_at(last_checked(d)) < timedelta(hours=STALE_HOURS)
                and d.get("refreshStatus", "ok") == "ok")
    return {"within24Hours": fresh, "needsRecheck": len(deals) - fresh, "total": len(deals)}


def checkpoint(previous, deals, hist, state, requests, attempted, refreshed, had_error):
    """Keep observations as well as reservations if a long runner is interrupted."""
    core.finalize_history(hist)
    discounts = core.apply_price_stats(deals, hist)
    for deal in deals:
        deal["lastCheckedAt"] = last_checked(deal)
    core.save_history(hist)
    now = datetime.now(timezone.utc)
    previous.update(deals=deals, count=len(deals), lastRunAt=core.kst_str(now),
                    freshnessStats=freshness_stats(deals, now),
                    refreshRun={"requests": requests, "attempted": attempted,
                                "refreshed": refreshed, "error": had_error},
                    priceStats={"products": len(hist["products"]), "discounts": discounts})
    report = metrics.coverage_report(deals, state, now)
    previous["coverage"] = {k: report[k] for k in ("generatedAt", "measurementStartedAt", "daily")}
    previous["coverage"]["missing72HoursOrRepeated"] = len(report["missing72HoursOrRepeated"])
    if refreshed:
        previous["updatedAt"] = core.kst_str(now)
    core.write_json(previous)


def main(argv):
    now = datetime.now(timezone.utc)
    previous = core.load_previous()
    deals = previous.get("deals") or []
    state = load_state()
    # GitHub supplies this event name to scheduled runs. Keep manual targeted
    # modes available, but every schedule always revisits the whole catalog.
    event_name = os.environ.get("GITHUB_EVENT_NAME")
    full_sweep = "--full-sweep" in argv or event_name == "schedule"
    retry_mode = "--retry-unconfirmed" in argv
    probe_mode = "--probe-paused" in argv
    if probe_mode and (event_name != 'workflow_dispatch' or retry_mode):
        raise ValueError('Recovery probe is only available through a manual workflow dispatch')
    if full_sweep and retry_mode:
        raise ValueError("Choose either full sweep or targeted retry")
    cohort = {}
    if retry_mode:
        cohort = json.loads((core.ROOT / "data/retry_targets.json").read_text(encoding="utf-8"))["products"]
        # Subsequent targeted runs must not spend requests on already recovered
        # offers. Keep the original cohort file intact for cumulative auditing.
        confirmed_today = metrics.observed_ids(deals, metrics.day_key(now))
        cohort = {pid: entry for pid, entry in cohort.items() if pid not in confirmed_today}
    limit = max(0, min(RUN_CAP, int(core._opt(argv, "--max-requests") or 600)))
    if probe_mode:
        limit = min(limit, 1)
    assume_used = max(0, int(core._opt(argv, "--assume-used") or 0))
    if "--dry-run" in argv:
        simulated, used = copy.deepcopy(state), set()
        retry_counts = {}
        count = 0
        for slot in range(limit):
            choice = (retry_queries.choose(deals, simulated, cohort, retry_counts, set(), used, metrics.day_key(now))
                      if retry_mode else choose_search(deals, simulated, now, used, slot % 2 == 0, full_sweep,
                                   {pid for pid, r in simulated["products"].items() if r.get("auditSelected")})
                      )
            if not choice:
                break
            deal, query, strategy = choice
            used.add(query)
            simulated["products"].setdefault(str(deal["productId"]), {})["lastAttemptAt"] = core.kst_str(now)
            simulated["products"][str(deal["productId"])]["auditSelected"] = True
            retry_counts[str(deal["productId"])] = retry_counts.get(str(deal["productId"]), 0) + 1
            count += 1
            print(f"[plan] {strategy} | {deal['productId']} | {last_checked(deal)} | {query}")
        print(f"[dry-run] 기존 상품 {len(deals)}개 · 최대 검색 {count}회 · 실제 결과에 따라 다음 대상 재선정 · API/파일 변경 없음")
        return 0
    access = os.environ.get("COUPANG_ACCESS_KEY", "").strip()
    secret = os.environ.get("COUPANG_SECRET_KEY", "").strip()
    if not access or not secret:
        print("[error] COUPANG_ACCESS_KEY / COUPANG_SECRET_KEY 가 없습니다.", file=sys.stderr)
        return 2
    original_prices = {str(d["productId"]): d.get("productPrice") for d in deals}
    run = {"startedAt": core.kst_str(now), "mode": "recovery_probe" if probe_mode else "retry_unconfirmed" if retry_mode else "full_sweep" if full_sweep else "daily",
           "githubRunId": os.environ.get("GITHUB_RUN_ID"),
           "githubRunAttempt": os.environ.get("GITHUB_RUN_ATTEMPT", "1"), "requests": 0}
    if retry_mode:
        run["targetIds"] = sorted(cohort)
    def blocked_report(reason):
        run['blockStatus'] = {k:state.get(k) for k in ('apiPaused','pauseReason','blockedUntil','lastError','recovery')}
        save_run_report(deals, run, {}, set(), original_prices, True, reason)
    blocked_until = parse_at(state.get("blockedUntil"))
    recovery = state.get('recovery') or {}
    pending_recovery = bool(state.get('apiPaused') or recovery.get('pending') or blocked_until)
    manual_required = bool(recovery.get('manualRequired') or recovery_policy.requires_manual(state.get('lastError'),state.get('pauseReason','')))
    manual_full_run = event_name == 'workflow_dispatch' and full_sweep and limit == RUN_CAP and not probe_mode
    auto_probe = ((event_name == 'schedule' or manual_full_run) and pending_recovery
                  and not manual_required and blocked_until is not None and now >= blocked_until)
    if state.get("apiPaused") and not probe_mode and not auto_probe:
        print("[skip] API paused; waiting for recovery window or required manual correction")
        blocked_report('api_paused')
        return 1
    if core.cooldown_active(now) or (blocked_until and now < blocked_until):
        print("[skip] API 쿨다운 중")
        blocked_report('cooldown')
        return 0
    if probe_mode and not blocked_until and state.get('apiPaused'):
        blocked_report('missing_cooldown_evidence')
        return 1
    if pending_recovery and not probe_mode and not auto_probe:
        blocked_report('manual_review_required' if manual_required else 'missing_cooldown_evidence')
        return 1
    probe_pending = probe_mode or auto_probe
    if auto_probe:
        run['automaticRecovery'] = True
    usage = core.load_usage()
    hist = core.load_history()
    core.reconcile_from_previous(hist, previous)
    attempted = refreshed = requests = 0
    used_queries = set()
    observed_run = set()
    targeted_run, outcomes_run = set(), {}
    retry_counts = {}
    stop_reason = "request_limit"
    had_error = False
    started = time.monotonic()
    for slot in range(limit):
        if time.monotonic() - started >= 90 * 60:
            stop_reason = "runtime_limit"
            print("[stop] Runtime budget reached; remaining offers stay queued")
            break
        now = datetime.now(timezone.utc)
        choice = (retry_queries.choose(deals, state, cohort, retry_counts, observed_run, used_queries, metrics.day_key(now))
                  if retry_mode else choose_search(deals, state, now, used_queries, slot % 2 == 0, full_sweep,
                               targeted_run | observed_run if full_sweep else None))
        if probe_pending:
            failed = next((event for event in reversed(state.get('metrics',{}).get('requests',[]))
                           if event.get('status') == 'api_error'), None)
            failed_target = next((d for d in deals if failed and str(d['productId']) == failed.get('targetId')), None)
            proven = [d for d in deals if saved_queries(d, state)]
            if failed_target and failed.get('query'):
                choice = (failed_target, failed['query'], 'recovery_probe')
            elif proven:
                target = max(proven, key=lambda d:last_checked(d) or '')
                choice = (target, saved_queries(target, state)[0], 'recovery_probe')
            else:
                choice = choose_search(deals, state, now, set(), False, True, set())
        if not choice:
            stop_reason = "queue_complete"
            break
        target, query, strategy = choice
        # Outside calls conservatively consume both minute and daily headroom.
        budget_usage = retained_usage(usage, now) + [now] * assume_used
        wait = budget_wait(budget_usage, now)
        if wait is None or assume_used >= MINUTE_CAP:
            stop_reason = "safe_budget"
            print("[skip] Safe request budget exhausted")
            break
        if wait:
            time.sleep(wait)
        now = datetime.now(timezone.utc)
        pid = str(target["productId"])
        record = state["products"].setdefault(pid, {})
        used_queries.add(query)
        confirmed_before = metrics.observed_ids(deals, metrics.day_key(now))
        observed = set()
        at = core.kst_str(now)
        record.update(lastAttemptAt=at, attempts=record.get("attempts", 0) + 1, query=query)
        target["lastAttemptAt"] = at
        attempted += 1
        targeted_run.add(pid)
        retry_counts[pid] = retry_counts.get(pid, 0) + 1
        # Reserve the request BEFORE network I/O, including failed requests.
        usage = retained_usage(usage, datetime.now(timezone.utc))
        usage.append(datetime.now(timezone.utc))
        core.save_usage(usage)
        if probe_pending:
            # Reserve the next recovery window BEFORE IO. A crash/timeout must
            # not turn the next scheduled job into another immediate probe.
            rec = state.setdefault('recovery', {})
            rec.update(failureCount=max(1,int(rec.get('failureCount',1)))+1,
                       pending=True, probeReserved=True, lastProbeAt=at)
            state['blockedUntil'] = core.kst_str(recovery_policy.cooldown_deadline(now,rec['failureCount']))
        event = metrics.record_request(state, now, query, strategy, pid, "interrupted", set(), set())
        save_state(state)
        requests += 1
        event["apiStatus"] = "interrupted"
        params = {"keyword": query, "limit": core.LIMIT}
        if os.environ.get("COUPANG_SUB_ID"):
            params["subId"] = os.environ["COUPANG_SUB_ID"]
        phase = 'request'
        try:
            payload = core.api_get(core.API_PATH, params, access, secret)
            phase = 'response_validation'
            if not isinstance(payload, dict):
                raise ApiResponseError('Response is not an object')
            if payload.get("rCode") not in (0, "0"):
                raise ApiResponseError(payload.get('rMessage') or payload.get('message') or 'API returned an error response', payload.get('rCode', payload.get('code')))
            data = payload.get("data")
            items = data.get("productData") if isinstance(data, dict) else data
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                raise ApiResponseError("Invalid productData")
            event.update(apiStatus="ok", returnedCount=len(items))
            phase = 'price_processing'
            event["sameProductOffers"] = [{"productId": str(x.get("productId")),
                "vendorItemId": core.vendor_item_id(x), "productName": x.get("productName"),
                "productUrl": x.get("productUrl"), "price": x.get("productPrice"),
                "isRocket": x.get("isRocket")} for x in items if str(x.get("productId")) == pid]
            result = apply_result(target, items, at, hist)
            if result == "option_mismatch" and not probe_mode:
                result = apply_option_replacement(target, items, at, hist)
                if result == "ok":
                    original_prices[pid] = target["productPrice"]
            # One search can refresh other EXISTING exact offers too, but never add unrelated products.
            for other in deals:
                if other is target or not any(exact_offer(other, x) for x in items):
                    continue
                status = apply_result(other, items, at, hist)
                other["refreshStatus"] = status
                outcomes_run[str(other["productId"])] = status
                if status == "ok":
                    observed.add(str(other["productId"]))
                    remember_success(other, state, query, at)
                    state["products"].setdefault(str(other["productId"]), {}).update(
                        lastAttemptAt=at, consecutiveMisses=0, status="ok")
        except Exception as exc:
            result = "api_error"
            had_error = True
            if phase != 'price_processing':
                event["apiStatus"] = "error"
            detail = {'at':at, 'phase':phase, 'exceptionType':type(exc).__name__,
                      'message':safe_error_text(str(exc),access,secret)}
            if isinstance(exc, ApiResponseError):
                detail['apiCode'] = safe_error_text(exc.code,access,secret)
            if isinstance(exc, urllib.error.HTTPError):
                detail['httpStatus'] = exc.code
                if exc.headers and exc.headers.get('Retry-After'):
                    detail['retryAfter'] = safe_error_text(exc.headers.get('Retry-After'),access,secret)
                try:
                    error_body = json.loads(exc.read(8192).decode('utf-8'))
                    detail['apiCode'] = safe_error_text(error_body.get('rCode', error_body.get('code')),access,secret)
                    detail['message'] = safe_error_text(error_body.get('rMessage',error_body.get('message')),access,secret)
                except Exception:
                    pass
            event['error'] = detail
            state['lastError'] = detail
            run['error'] = detail
            print('[error] ' + json.dumps(detail,ensure_ascii=False))
            rec = state.setdefault('recovery', {})
            failures = int(rec.get('failureCount',0)) + (0 if rec.get('probeReserved') else 1)
            kind = recovery_policy.classify_error(detail)
            rec.update(failureCount=max(1,failures), pending=True, probeReserved=False,
                       kind=kind, manualRequired=recovery_policy.requires_manual(detail))
            state['blockedUntil'] = core.kst_str(recovery_policy.cooldown_deadline(
                datetime.now(timezone.utc), rec['failureCount'], detail.get('retryAfter'), kind=kind))
            state['pauseReason'] = f"{kind}: {detail.get('httpStatus') or detail.get('apiCode') or detail['exceptionType']}"
            if phase != 'price_processing':
                state['apiPaused'] = True
            if isinstance(exc, urllib.error.HTTPError):
                event['httpStatus'] = exc.code
        if probe_pending and not had_error:
            state.setdefault('recoveryHistory',[]).append({'at':at,'previousReason':state.get('pauseReason'),
                'previousBlockedUntil':core.kst_str(blocked_until) if blocked_until else None,
                'automatic':auto_probe,'githubRunId':os.environ.get('GITHUB_RUN_ID')})
            for key in ('apiPaused','pauseReason','blockedUntil'):
                state.pop(key,None)
            state['recovery'].update(pending=False,probeReserved=False,awaitingHealthySweep=True)
            run['recoverySucceeded'] = True
            probe_pending = False
            if probe_mode:
                stop_reason = 'recovery_probe_complete'
        target["refreshStatus"] = result
        record.update(status=result, consecutiveMisses=0 if result == "ok" else record.get("consecutiveMisses", 0) + 1)
        if result == "ok":
            observed.add(pid)
            remember_success(target, state, query, at)
        outcomes_run[pid] = result
        observed_run.update(observed)
        refreshed = len(observed_run)
        event.update(status=result, observedIds=sorted(observed), newTodayIds=sorted(observed - confirmed_before))
        print(f"[refresh] {pid}: {result}; API={event['apiStatus']}; exact observations={len(observed)}")
        save_state(state)
        run["requests"] = requests
        run['recoveryStatus'] = copy.deepcopy(state.get('recovery',{}))
        run['nextProbeAt'] = state.get('blockedUntil')
        save_run_report(deals, run, outcomes_run, observed_run, original_prices)
        if requests % 25 == 0:
            checkpoint(previous, deals, hist, state, requests, attempted, refreshed, had_error)
        if had_error:
            stop_reason = "api_error"
            break
    if not had_error and full_sweep and stop_reason == 'queue_complete':
        # One successful probe alone is not enough to reset consecutive failure
        # backoff. Reset only after the remaining full sweep completes normally.
        state.pop('recovery',None)
        save_state(state)
    if attempted:
        checkpoint(previous, deals, hist, state, requests, attempted, refreshed, had_error)
    run['recoveryStatus'] = copy.deepcopy(state.get('recovery',{}))
    run['nextProbeAt'] = state.get('blockedUntil')
    save_run_report(deals, run, outcomes_run, observed_run, original_prices, True, stop_reason)
    print(f"[done] API {requests}회 · 재확인 대상 {attempted}개 · 가격 관측 {refreshed}개")
    return 1 if had_error else 0


if __name__ == "__main__":
    with collection_lock():
        sys.exit(main(sys.argv[1:]))

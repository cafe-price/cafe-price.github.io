"""Conservative recovery policy; never override server denial or retry deadlines."""
import math
import re
from datetime import timedelta, timezone
from email.utils import parsedate_to_datetime


def classify_error(detail, legacy_reason=''):
    detail = detail or {}
    status = str(detail.get('httpStatus', ''))
    code = str(detail.get('apiCode', '')).lower()
    message = str(detail.get('message', '')).lower()
    text = ' '.join((code, message, str(legacy_reason).lower()))
    if (status in ('401', '403') or code in ('401', '403') or
        re.search(r'http\s+(401|403)\b|unauthori[sz]ed|not.authori[sz]ed|auth[_ -]?(?:error|fail)|forbidden|access.denied|invalid.signature|signature.*expired|invalid.*key|expired.*key|invalid.hmac|hmac.*invalid|인증|권한|영구|permanent|account.*(?:suspend|disabled)|계정.*(?:정지|차단)|비정상.*누적|abuse|banned', text) or
        'unknown error occurred, please contact api-gateway channel' in text):
        return 'authorization'
    if status == '429' or code == '429' or re.search(r'rate.limit|too.many|quota|e_limit|limit.exceed|호출.*(?:제한|초과)', text):
        return 'rate_limit'
    if (status.startswith('4') or code in ('400', '404', '405', '422') or
        re.search(r'invalid.parameter|bad.request', text)):
        return 'client_error'
    if detail.get('phase') == 'price_processing':
        return 'processing'
    if status.startswith('5') or detail.get('exceptionType') in ('TimeoutError', 'URLError', 'ConnectionError'):
        return 'transient'
    return 'unknown'


def requires_manual(detail, legacy_reason=''):
    return classify_error(detail, legacy_reason) in ('authorization', 'client_error')


def cooldown_deadline(now, failure_count, retry_after=None, *, kind=None):
    """Back off confirmed transient failures in minutes. Honor longer server waits."""
    count = max(1, int(failure_count))
    if kind == 'transient':
        minutes = min(360, 15 * 2 ** min(count - 1, 5))
        deadline = now + timedelta(minutes=minutes)
    else:
        hours = min(168, 24 * 2 ** min(count - 1, 3))
        deadline = now + timedelta(hours=hours, minutes=1)
    if retry_after is not None:
        try:
            value = str(retry_after).strip()
            if re.fullmatch(r'\d+(?:\.\d+)?', value):
                seconds = float(value)
                if not math.isfinite(seconds):
                    raise ValueError('nonfinite delay')
                requested = now + timedelta(seconds=seconds)
            else:
                requested = parsedate_to_datetime(value)
                if requested.tzinfo is None:
                    requested = requested.replace(tzinfo=timezone.utc)
            deadline = max(deadline, requested)
        except (ValueError, TypeError, OverflowError):
            pass
    deadline = deadline.astimezone(timezone.utc)
    # Persisted timestamps have minute precision: never truncate a server wait.
    if deadline.second or deadline.microsecond:
        deadline = deadline.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return deadline

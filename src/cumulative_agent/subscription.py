"""Conservative subscription allocation and latest-start forecasting (percent units)."""
def plan(limits, state, timestamp, allocation=20, margin=1, latest_hours=24):
    windows = [limits.get(k) for k in ('primary', 'secondary') if limits.get(k)]
    weekly = next((w for w in windows if w['windowDurationMins'] >= 10080), None)
    short = next((w for w in windows if w['windowDurationMins'] < 10080), None)
    result = {'allowed': False, 'mode': 'unknown', 'reason': 'Лимиты недоступны', 'forecast_seconds': None}
    if not weekly or not short or weekly['resetsAt'] <= timestamp or short['resetsAt'] <= timestamp:
        return result
    reset = weekly['resetsAt']
    same_cycle = state.get('reset') == reset
    consumed = state.get('consumed', 0) if same_cycle else 0
    samples = [s for s in state.get('samples', []) if s.get('seconds', 0) > 0]
    total_week = sum(s.get('weekly', 0) for s in samples)
    total_short = sum(s.get('short', 0) for s in samples)
    seconds = sum(max(60,s['seconds']) for s in samples)
    remaining = max(0, 100 - weekly['usedPercent'] - margin)
    # Average observed service throughput, reduced by 25% to allow interruptions.
    rate = total_week / seconds * .75 if total_week >= 2 and len(samples) >= 3 else None
    ratio = total_week / total_short if total_short >= 2 and total_week >= 2 else None
    estimate = None
    if rate and ratio:
        left, elapsed = remaining, 0
        capacity = max(0, 100-short['usedPercent']-margin) * ratio
        refill = max(0, short['resetsAt']-timestamp)
        period = short['windowDurationMins']*60
        # Account for waiting for short-window resets, not just active runtime.
        for _ in range(100):
            if left <= capacity:
                elapsed += left / rate
                estimate = elapsed
                break
            elapsed += capacity / rate
            left -= capacity
            elapsed = max(elapsed, refill)
            refill = elapsed + period
            capacity = (100-margin) * ratio
    seconds_left = reset-timestamp
    lead = 5*3600 if estimate is None else min(latest_hours*3600, max(1800, estimate*1.15+900))
    late = bool((same_cycle and state.get('late')) or seconds_left <= lead)
    per_run = max(margin, max((s.get('weekly',0) for s in samples[-10:]), default=margin))
    allowed = remaining >= per_run and short['usedPercent'] < 100-margin and (late or consumed+per_run <= allocation)
    result.update(allowed=allowed, mode='late' if late else 'normal',
                  reason='Использование остатка перед сбросом' if late else 'Обычный режим: до 20% для агента',
                  forecast_seconds=estimate, start_at=reset-lead, reset_at=reset,
                  weekly_remaining_percent=max(0,100-weekly['usedPercent']),
                  short_remaining_percent=max(0,100-short['usedPercent']),
                  agent_used_percent=consumed, normal_allocation_percent=allocation,
                  samples=len(samples), personal_reserve_percent=margin)
    if not allowed:
        result['reason']='Сохраняем личный резерв или ждём сброса лимита'
    return result

import time
import json
import os
import uuid

# --- ARTIFICIAL COLD START PARAMETERS ---
_IS_COLD = True
_LAST_INVOKE_TIME = 0
SIMULATED_TAU_SEC = float(os.environ.get('SIMULATED_TAU_SEC', '60'))
_CONTAINER_ID = os.environ.get('DOMINO_CONTAINER_ID') or uuid.uuid4().hex

def simulate_work(duration_ms):
    """
    Simulate computation for a given duration in milliseconds.
    """
    start_time = time.time()
    while (time.time() - start_time) * 1000 < duration_ms:
        _ = 1 + 1

def get_response(event, context, duration_ms, init_penalty_ms=None):
    global _IS_COLD, _LAST_INVOKE_TIME
    
    now = time.time()
    is_warmup = event.get('warmup', False)
    if init_penalty_ms is None:
        init_penalty_ms = int(os.environ.get('INIT_PENALTY_MS', '5000'))
    force_warm = os.environ.get('FORCE_WARM', '0') == '1'
    detect_mode = os.environ.get('COLD_DETECT_MODE', 'simulated')
    extra_sleep_ms = int(event.get('extra_sleep_ms', 0) or 0)
    
    # Identify cold start
    idle_time = now - _LAST_INVOKE_TIME if _LAST_INVOKE_TIME > 0 else 0
    if detect_mode == 'real':
        should_sim_cold = (not force_warm) and _IS_COLD
    else:
        should_sim_cold = (not force_warm) and (_IS_COLD or (idle_time > SIMULATED_TAU_SEC))
    
    if should_sim_cold:
        # 1. ALWAYS execute initialization penalty if cold
        time.sleep(init_penalty_ms / 1000.0)
        _IS_COLD = False
    elif force_warm:
        _IS_COLD = False
    
    _LAST_INVOKE_TIME = time.time()

    # 2. ALWAYS execute simulation work if NOT a warmup request
    # This ensures Cold Latency = Init + Exec
    if not is_warmup:
        simulate_work(duration_ms)
        if extra_sleep_ms > 0:
            time.sleep(extra_sleep_ms / 1000.0)
    
    return {
        'statusCode': 200,
        'body': json.dumps({
            'function_name': os.environ.get('AWS_LAMBDA_FUNCTION_NAME', 'unknown'),
            'duration_ms': duration_ms if not is_warmup else 0,
            'is_warmup': is_warmup,
            'was_cold': should_sim_cold,
            'request_id': context.aws_request_id,
            'log_stream_name': getattr(context, 'log_stream_name', None),
            'container_id': _CONTAINER_ID,
        })
    }

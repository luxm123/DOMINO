import sys
import os

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

try:
    from common.utils import get_response
except ImportError:
    from utils import get_response


def lambda_handler(event, context):
    full_func_name = os.environ.get('AWS_LAMBDA_FUNCTION_NAME', 'unknown')

    func_key = 'unknown'
    for key in ['cs_a', 'cs_b', 'cs_c']:
        if key in full_func_name:
            func_key = key
            break

    configs = {
        'cs_a': {'exec_ms': 500},
        'cs_b': {'exec_ms': 800},
        'cs_c': {'exec_ms': 300},
    }

    config = configs.get(func_key, {'exec_ms': 500})
    if func_key == 'cs_b':
        sleep_ms = event.get('sleep_ms')
        if sleep_ms is not None:
            event = dict(event)
            event['extra_sleep_ms'] = int(sleep_ms)
    return get_response(event, context, config['exec_ms'])


import time
import threading
from .lambda_client import LambdaClient
from .event_logger import EventLogger

class WorkflowExecutor:
    def __init__(self, lambda_client, state_manager=None):
        self.client = lambda_client
        self.state_manager = state_manager
        self.logger = EventLogger()

    def execute_chain(self, chain, ping_others=False, ping_interval_sec=180):
        """
        Execute a linear chain of functions.
        If ping_others is True, it will ping subsequent functions to keep them warm
        while the current function is running (Scenario C/D control).
        """
        results = []
        workflow_start = time.time()
        
        for i, func_name in enumerate(chain):
            ping_threads = []
            stop_event = None
            if ping_others and i < len(chain) - 1:
                stop_event = threading.Event()
                remaining = chain[i+1:]
                for target in remaining:
                    t = threading.Thread(target=self._keep_warm, args=(target, stop_event, ping_interval_sec))
                    t.start()
                    ping_threads.append(t)
            
            # Execute current function
            step_start = time.time()
            res = self.client.invoke(func_name)
            step_end = time.time()
            
            res['step_latency_ms'] = (step_end - step_start) * 1000
            res['function_name'] = func_name
            results.append(res)
            if stop_event is not None:
                stop_event.set()
                for t in ping_threads:
                    t.join(timeout=1.0)
        
        workflow_end = time.time()
        total_latency = (workflow_end - workflow_start) * 1000
        
        return {
            'total_latency_ms': total_latency,
            'steps': results
        }

    def _keep_warm(self, function_name, stop_event, ping_interval_sec):
        while not stop_event.is_set():
            self.client.invoke(function_name, payload={'warmup': True})
            stop_event.wait(timeout=ping_interval_sec)

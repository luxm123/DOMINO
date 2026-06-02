import yaml
import os

class MarkovModel:
    def __init__(self, dag_config, model_params=None, variant="domino"):
        self.dag = dag_config
        self.params = model_params or {}
        self.variant = variant

    def _reachable_multihop_successors(self, start_nodes, max_depth):
        nodes = self.dag.get('nodes', {})
        seen = set()
        frontier = [(n, 1) for n in start_nodes]
        out = []
        while frontier:
            node_id, depth = frontier.pop(0)
            if node_id in seen:
                continue
            seen.add(node_id)
            out.append(node_id)
            if depth >= max_depth:
                continue
            cfg = nodes.get(node_id, {})
            succ = cfg.get('next', [])
            probs = cfg.get('prob')
            if probs:
                continue
            if not succ:
                continue
            for s in succ:
                frontier.append((s, depth + 1))
        return out

    def compute_optimal_warmup(self):
        """
        Step 1: Offline Analysis
        Analyzes the DAG and produces a warmup decision table.
        """
        warmup_table = {}
        nodes = self.dag.get('nodes', {})

        enable_multihop = self.variant not in ("domino_no_multihop", "domino_no_multihop_no_branch")
        enable_branch_opt = self.variant not in ("domino_no_branch", "domino_no_multihop_no_branch")
        branch_threshold = float(self.params.get('branch_threshold', 0.7))
        multihop_depth = int(self.params.get('multihop_depth', 2))
        
        for node_id, config in nodes.items():
            successors = config.get('next', [])
            probs = config.get('prob')
            
            if not successors:
                continue
            
            # Simplified Decision Logic for DOMINO:
            # 1. Chain: Always warm up successor on start.
            # 2. Fanout: Warm up all successors on start (or prioritize critical path).
            # 3. Branch: Warm up high-probability successor on start, 
            #    OR wait for output signal if probabilities are close.
            
            if probs: # Branch
                if not enable_branch_opt:
                    warmup_table[node_id] = {
                        "successors_to_warm": successors,
                        "timing": "on_start",
                        "delay_ms": 0
                    }
                else:
                    max_prob = max(probs)
                    if max_prob > branch_threshold:
                        idx = probs.index(max_prob)
                        warmup_table[node_id] = {
                            "successors_to_warm": [successors[idx]],
                            "timing": "on_start",
                            "delay_ms": 0
                        }
                    else:
                        warmup_table[node_id] = {
                            "successors_to_warm": [],
                            "timing": "on_output"
                        }
            else: # Chain or Fanout
                if enable_multihop:
                    succ_to_warm = self._reachable_multihop_successors(successors, max_depth=max(1, multihop_depth))
                else:
                    succ_to_warm = list(successors)
                warmup_table[node_id] = {
                    "successors_to_warm": succ_to_warm,
                    "timing": "on_start",
                    "delay_ms": 0
                }
                
        return warmup_table

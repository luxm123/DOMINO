import csv
import os
import time

class EventLogger:
    def __init__(self, output_dir='data'):
        self.output_dir = output_dir
        if not os.path.exists(output_dir):
            os.makedirs(output_dir)

    def log_workflow(self, experiment_name, data):
        """
        Log workflow execution results to CSV.
        Handles varying number of steps and keys across different runs.
        """
        file_path = os.path.join(self.output_dir, f"{experiment_name}.csv")
        file_exists = os.path.exists(file_path)
        
        total_warmup_calls = data.get('warmup_call_count', 0)

        # Flatten data for CSV
        row = {
            'timestamp': time.time(),
            'total_latency_ms': data['total_latency_ms'],
            'warmup_call_count': total_warmup_calls
        }
        
        for i, step in enumerate(data['steps']):
            # Use the node/function name if available, otherwise index
            node_id = step.get('node') or step.get('function_name') or f"step_{i}"
            
            row[f"{node_id}_latency_ms"] = step.get('latency_ms') or step.get('step_latency_ms') or step.get('duration_ms')
            row[f"{node_id}_lambda_duration_ms"] = step.get('lambda_duration_ms')
            row[f"{node_id}_is_warmup"] = step.get('is_warmup')
            row[f"{node_id}_was_cold"] = step.get('was_cold')
            row[f"{node_id}_status"] = step.get('status')
            row[f"{node_id}_container_id"] = step.get('container_id')
            row[f"{node_id}_log_stream_name"] = step.get('log_stream_name')
            row[f"{node_id}_request_id"] = step.get('request_id')
            row[f"{node_id}_error_type"] = step.get('error_type')
            row[f"{node_id}_error"] = step.get('error')

        # To handle dynamic keys (especially in 'branch' workflow), 
        # we read existing headers if file exists.
        existing_headers = None
        existing_rows = None
        if file_exists and os.path.getsize(file_path) > 0:
            try:
                with open(file_path, 'r', newline='') as f:
                    reader = csv.DictReader(f)
                    existing_headers = reader.fieldnames
                    existing_rows = list(reader)
            except Exception:
                existing_headers = None
                existing_rows = None

        if existing_headers:
            combined = list(dict.fromkeys(list(existing_headers) + list(row.keys())))
            if combined != list(existing_headers):
                with open(file_path, 'w', newline='') as f:
                    writer = csv.DictWriter(f, fieldnames=combined, extrasaction='ignore')
                    writer.writeheader()
                    for r in existing_rows or []:
                        writer.writerow(r)
                    writer.writerow(row)
                return

        with open(file_path, 'a', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=row.keys(), extrasaction='ignore')
            if not file_exists:
                writer.writeheader()
            writer.writerow(row)

    def log_calibration(self, function_name, stage, data):
        """
        Log calibration results.
        """
        file_path = os.path.join(self.output_dir, f"calibration_{function_name}_{stage}.csv")
        file_exists = os.path.exists(file_path)
        
        with open(file_path, 'a', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=data[0].keys())
            if not file_exists:
                writer.writeheader()
            writer.writerows(data)

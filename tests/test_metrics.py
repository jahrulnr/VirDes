import unittest

from desktop.control.metrics import MetricsRegistry


class MetricsRegistryTests(unittest.TestCase):
    def test_prometheus_output_includes_counters(self):
        metrics = MetricsRegistry()
        metrics.inc("virdes_input_batches_total", 2)
        output = metrics.prometheus()
        self.assertIn("virdes_input_batches_total 2", output)
        self.assertIn("# TYPE virdes_input_batches_total counter", output)


if __name__ == "__main__":
    unittest.main()

import unittest
from run import nginx_config


class TopologyTest(unittest.TestCase):
    def test_one_replica_uses_same_proxy_as_two(self):
        one = nginx_config(['api1'])
        two = nginx_config(['api1', 'api2'])
        self.assertIn('server api1:8000;', one)
        self.assertNotIn('server api2:8000;', one)
        self.assertEqual(one, two.replace('    server api2:8000;\n', ''))

    def test_proxy_reports_backend_and_does_not_retry_requests(self):
        text = nginx_config(['api1', 'api2'])
        self.assertIn('add_header X-Backend $upstream_addr always;', text)
        self.assertIn('proxy_next_upstream off;', text)
        self.assertIn('zone library 64k;', text)  # Round-robin state shared by Nginx workers.

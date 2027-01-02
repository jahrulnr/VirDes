import unittest

from desktop.control.screen_access import nginx_maps

HEADER = "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
DEFAULT = "eth0\t00000000\t010012AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
SUBNET = "eth0\t000012AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
SECOND = "eth1\t000113AC\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"
DESKTOP_DEFAULT = "eth0\t00000000\t0141A8C0\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"


class ScreenAccessTests(unittest.TestCase):
    def test_the_default_route_and_docker_desktop_are_inside(self):
        text = nginx_maps("TOKEN", HEADER + DEFAULT + SUBNET)
        self.assertEqual(
            text,
            "geo $virdes_source_inside {\n"
            "  default 1;\n"
            "  192.168.65.1/32 0;\n"
            "  172.18.0.1/32 0;\n"
            "}\n"
            'map "" $virdes_session_body {\n'
            '  default \'{"humanToken":"TOKEN"}\';\n'
            "}\n",
        )

    def test_connected_subnets_do_not_appear(self):
        text = nginx_maps("TOKEN", HEADER + DEFAULT + SUBNET + SECOND)
        self.assertNotIn("172.18.0.0/16", text)
        self.assertNotIn("172.19.1.0/24", text)
        self.assertNotIn("127.0.0.0/8", text)

    def test_no_default_route_gives_only_the_desktop_line(self):
        text = nginx_maps("TOKEN", HEADER + SUBNET)
        self.assertEqual(
            text,
            "geo $virdes_source_inside {\n"
            "  default 1;\n"
            "  192.168.65.1/32 0;\n"
            "}\n"
            'map "" $virdes_session_body {\n'
            '  default \'{"humanToken":"TOKEN"}\';\n'
            "}\n",
        )

    def test_a_default_gateway_of_192_168_65_1_is_listed_once(self):
        text = nginx_maps("TOKEN", HEADER + DESKTOP_DEFAULT + SUBNET)
        self.assertEqual(text.count("192.168.65.1/32 0;"), 1)

    def test_an_empty_token_empties_the_session_body(self):
        text = nginx_maps("", HEADER + DEFAULT + SUBNET)
        self.assertIn('  default "";\n', text)
        self.assertNotIn("humanToken", text)

    def test_a_token_that_could_break_the_nginx_string_is_refused(self):
        for token in ('a"b', "a'b", "a;b", "a b", "a}b"):
            with self.subTest(token), self.assertRaises(ValueError):
                nginx_maps(token, HEADER + DEFAULT + SUBNET)


if __name__ == "__main__":
    unittest.main()

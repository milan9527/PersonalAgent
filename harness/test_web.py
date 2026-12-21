import socket
import unittest
from unittest.mock import Mock, patch

from harness.web import fetch_public


class WebFetchTest(unittest.TestCase):
    def fetch(self, markup):
        response = Mock(status=200, headers={"Content-Type":"text/html; charset=utf-8"})
        response.read.return_value = markup.encode()
        address = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        with patch("socket.getaddrinfo", return_value=[address]), patch("urllib3.HTTPSConnectionPool") as pool:
            pool.return_value.urlopen.return_value = response
            return fetch_public("https://example.com/")

    def test_static_article_keeps_its_page_title_and_needs_no_browser(self):
        page = self.fetch("<title>独立的网页标题</title><main><p>只有正文。</p><script>unused()</script></main>")
        self.assertEqual(page["title"], "独立的网页标题")
        self.assertIn(page["title"], page["body"]["content"])
        self.assertIn("只有正文。", page["body"]["content"])
        self.assertNotIn("unused()", page["body"]["content"])
        self.assertFalse(page["needsRender"])

    def test_script_only_page_offers_browser_even_with_a_title(self):
        page = self.fetch("<title>动态页面</title><body><div id='root'></div><script src='/app.js'></script></body>")
        self.assertTrue(page["needsRender"])

    def test_empty_responses_and_metadata_do_not_request_rendering(self):
        for markup in ("", "<body></body>", "<body><script type='application/ld+json'>{}</script></body>"):
            with self.subTest(markup=markup):
                self.assertFalse(self.fetch(markup)["needsRender"])

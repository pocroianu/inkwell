# -*- coding: utf-8 -*-

from unittest import TestCase

from defusedxml.common import DefusedXmlException

BOMB = '''<?xml version="1.0"?>
<!DOCTYPE lolz [
 <!ENTITY a "aaaaaaaaaa">
 <!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">
]>
<rss><channel><title>&b;</title></channel></rss>'''


class XMLTests(TestCase):
    def test_entities_are_refused(self):
        from backend.implementations import metadata_formats
        from backend.implementations.indexer_clients.torrent import Torznab
        from backend.implementations.indexer_clients.usenet import Newznab

        for module in (metadata_formats, Torznab, Newznab):
            parsers = [
                v for k, v in vars(module).items()
                if getattr(v, '__module__', '').startswith('defusedxml')
                or getattr(v, '__name__', '').startswith('defusedxml')
            ]
            self.assertTrue(parsers, module.__name__)
            for parser in parsers:
                func = getattr(parser, 'fromstring', parser)
                with self.assertRaises(DefusedXmlException):
                    func(BOMB)

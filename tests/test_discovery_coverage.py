"""Coverage regressions identified during the CIMB live pilot."""
from pathlib import Path
import sys
import unittest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import bulk_scrape_rosters as bulk

class DiscoveryCoverage(unittest.TestCase):
    def test_management_index_survives_many_board_biographies(self):
        biographies = [f'https://example.org/leadership/board-of-directors/person-{i}.html' for i in range(8)]
        board = 'https://example.org/leadership/board-of-directors.html'
        management = 'https://example.org/leadership/senior-management.html'
        result = bulk.rank_candidates(biographies + [board, management])
        self.assertIn(management, result)
        self.assertIn(board, result)
        self.assertLess(result.index(board), result.index(biographies[0]))
        self.assertLessEqual(len(result), 6)

    def test_discovery_deduplicates_and_ignores_unrelated_pages(self):
        board = 'https://example.org/board-of-directors.html'
        self.assertEqual(bulk.rank_candidates([board, board, 'https://example.org/contact.html']), [board])

class LeadershipUrls(unittest.TestCase):
    def test_pipe_and_newline_urls_are_separate_and_deduplicated(self):
        self.assertEqual(bulk.parse_leadership_urls(
            'https://example.org/board | https://example.org/management\nhttps://example.org/board'),
            ['https://example.org/board', 'https://example.org/management'])

    def test_empty_field(self):
        self.assertEqual(bulk.parse_leadership_urls(''), [])

if __name__ == '__main__':
    unittest.main()

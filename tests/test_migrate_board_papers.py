"""board_papers migration: creates the collection once, never touches an existing one, and locks final papers."""
from unittest import mock

from scripts import migrate_board_papers as m


class R:
    def __init__(self, status, body=None):
        self.status_code, self._b, self.text = status, body or {}, str(body or '')

    def json(self):
        return self._b


def test_creates_when_missing_and_posts_the_schema():
    with mock.patch.object(m.requests, 'get', return_value=R(404)), \
            mock.patch.object(m.requests, 'post', return_value=R(200)) as post:
        out = m.apply_migration('https://pb.example', 't', False)
    assert out['applied'] == ['board_papers']
    assert post.call_args.kwargs['json']['name'] == 'board_papers'


def test_dry_run_changes_nothing():
    with mock.patch.object(m.requests, 'get', return_value=R(404)), mock.patch.object(m.requests, 'post') as post:
        out = m.apply_migration('https://pb.example', 't', True)
    assert out['actions'] == ['create board_papers'] and not post.called


def test_existing_collection_is_left_alone():
    with mock.patch.object(m.requests, 'get', return_value=R(200, {'name': 'board_papers'})), \
            mock.patch.object(m.requests, 'post') as post:
        out = m.apply_migration('https://pb.example', 't', False)
    assert out['already_present'] == ['board_papers'] and not post.called


def test_unexpected_read_error_stops():
    import pytest
    with mock.patch.object(m.requests, 'get', return_value=R(500)):
        with pytest.raises(RuntimeError):
            m.apply_migration('https://pb.example', 't', False)


def test_only_admins_write_and_only_while_draft():
    s = m.BOARD_PAPERS_SCHEMA
    assert s['listRule'] == s['viewRule'] == '@request.auth.id != ""'
    assert 'role = "admin"' in s['createRule'] and '@request.data.status = "draft"' in s['createRule']
    assert 'status = "draft"' in s['updateRule'] and 'status = "draft"' in s['deleteRule']

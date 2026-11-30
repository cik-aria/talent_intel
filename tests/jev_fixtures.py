"""Deterministic provider responses; tests never call the paid Jev endpoint."""
from unittest.mock import Mock
from talent_ingest.jev import Evaluator


def response(score=.95):
    value = Mock(status_code=200)
    value.json.return_value = {'answers': {'supported': {'noul': score}}}
    return value


def evaluator(score=.95):
    return Evaluator(key='test-only', post=Mock(return_value=response(score)), sleep=lambda _: None)

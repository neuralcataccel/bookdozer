import json
import os
import tempfile
from pathlib import Path

# Hermetic configuration: tests never read a developer's config.local.json or touch real runtime data.
_TEST_HOME = Path(tempfile.mkdtemp(prefix='bookdozer-tests-'))
_TEST_CONFIG = _TEST_HOME / 'config.json'
_TEST_CONFIG.write_text(json.dumps({'runtime_root': str(_TEST_HOME / 'runtime'), 'library_root': str(_TEST_HOME / 'library'),
                                    'delivery': 'plex', 'plex_section': 9, 'auto_rank': False, 'starter_shelf': False}), encoding='utf-8')
os.environ['BOOKDOZER_CONFIG'] = str(_TEST_CONFIG)
for _key in [k for k in os.environ if k.startswith('BOOKDOZER_') and k != 'BOOKDOZER_CONFIG']:
    del os.environ[_key]

import pytest


@pytest.fixture(autouse=True)
def offline_speech_default(monkeypatch):
    # Application API tests must never probe/admit work through a live GPU
    # deployment. Native-specific tests opt in with explicitly mocked admission.
    from bookdozer import speech
    monkeypatch.setitem(speech.CONFIG,'speech_backend','cpu')
    monkeypatch.setitem(speech.CONFIG,'contextual_pauses',False)
    monkeypatch.delitem(speech.CONFIG,'jev_monthly_limit_usd',raising=False)
    monkeypatch.delitem(speech.CONFIG,'jev_owner_limit_usd',raising=False)

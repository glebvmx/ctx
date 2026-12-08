import json
from pathlib import Path
import runpy

import pytest


EXAMPLE = Path(__file__).resolve().parents[1] / "examples/linux-stable"
REPLAY = runpy.run_path(str(EXAMPLE / "run.py"))


@pytest.fixture
def recording():
    return json.loads((EXAMPLE / "record.json").read_text())


def test_reviewed_record_rejects_changed_answers(recording):
    REPLAY["verify_reviewed_record"](recording)
    recording["answer"]["answer_en"] = "Linux sends NBD_CMD_DISC only on the first connection."
    recording["answer"]["answer_ru"] = "Linux отправляет NBD_CMD_DISC только по первому соединению."
    with pytest.raises(ValueError, match="differs from the reviewed recording"):
        REPLAY["verify_reviewed_record"](recording)


def test_new_record_rejects_wrong_connection_scope(recording):
    recording["answer"].update(command="NBD_CMD_DISC", connections="first configured connection")
    passages = [dict(item, body="") for item in recording["evidence"]]
    with pytest.raises(ValueError, match="all configured connections"):
        REPLAY["verify"](recording, passages)

"""Keep vague status phrases out of staff-facing application copy."""
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
VAGUE_STATUS = re.compile(r'pending review|needs confirmation|not established', re.I)
VAGUE_UI_STATUS = re.compile(r'pending review|needs confirmation|not established|not determined', re.I)


def test_staff_facing_copy_names_the_missing_evidence_or_action():
    sources = list((ROOT / 'frontend/src').rglob('*.ts'))
    sources += list((ROOT / 'frontend/src').rglob('*.tsx'))
    sources += list((ROOT / 'backend/app').rglob('*.py'))
    findings = [f'{path.relative_to(ROOT)}:{number}'
                for path in sources
                for number, line in enumerate(path.read_text().splitlines(), 1)
                if (VAGUE_UI_STATUS if 'frontend/src' in str(path) else VAGUE_STATUS).search(line)]
    assert not findings, 'Replace vague UI copy at ' + ', '.join(findings)
